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
"""Atomic writers for Review Swarm reports, verdict JSON, and shared workflow scripts."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from commands.harness.ledger import get_harness_base_dir
from commands.harness.review_aggregation import SHORT_ID_DISPLAY_LEN
from commands.harness.review_swarm_status import REVIEW_SWARM_SUBDIR
from commands.harness.review_swarm_template import WORKFLOW_SCRIPT_TEMPLATE
from core.actor_policy import (
    ActorPolicy,
    resolve_expected_review_verdict_filename,
)
from lib.path_utils import atomic_write_text
from lib.workflow_lease_os import companion_path, exclusive_file_lock

REPORT_MD_FILENAME: str = "review_swarm_report.md"


def _repo_src_dir() -> Path:
    """Returns the `emu-dev-cli` `src` (or installed `lib`) root directory."""
    return Path(__file__).resolve().parents[2]


def shared_workflow_script_path(
    effective_root: Path,
    verdict_filename: str,
) -> Path:
    """Returns the per-checkout static `run_workflow` script path under `effective_root`."""
    script_key = f"{_repo_src_dir()}\0{verdict_filename}".encode("utf-8")
    checkout_id = hashlib.sha256(script_key).hexdigest()[:SHORT_ID_DISPLAY_LEN]
    return effective_root / f"run_review_swarm_workflow_{checkout_id}.py"


def generate_run_workflow_script(
    cache_root: Path | None = None,
    verdict_filename: str | None = None,
) -> str:
    """Generates the static single-wave 8-agent `run_workflow` Python script."""
    resolved_cache = (
        cache_root
        if cache_root is not None
        else (get_harness_base_dir() / REVIEW_SWARM_SUBDIR)
    )
    resolved_verdict = (
        verdict_filename
        if verdict_filename is not None
        else resolve_expected_review_verdict_filename()
    )
    return WORKFLOW_SCRIPT_TEMPLATE.format(
        repo_src_dir=repr(str(_repo_src_dir())),
        expected_cache_root=repr(str(resolved_cache)),
        verdict_filename_expr=repr(resolved_verdict),
    )


def write_static_workflow_script(
    script_path: Path,
    cache_root: Path,
    verdict_filename: str,
) -> None:
    """Atomically writes the shared workflow script when absent or outdated."""
    script_src = generate_run_workflow_script(
        cache_root=cache_root,
        verdict_filename=verdict_filename,
    )
    with exclusive_file_lock(companion_path(script_path, ".lock")):
        try:
            if script_path.read_text(encoding="utf-8") == script_src:
                return
        except (OSError, UnicodeDecodeError):
            pass
        atomic_write_text(script_path, script_src)


def write_review_swarm_verdict_artifacts(
    output_dir: Path,
    aggregated: dict[str, Any],
    *,
    verdict_filename: str | None = None,
    actor_policy: ActorPolicy | None = None,
    mirror_dir: Path | None = None,
) -> tuple[Path, Path, str]:
    """Atomically writes `review_swarm_report.md` and the policy verdict JSON."""
    resolved_verdict = (
        verdict_filename
        if verdict_filename is not None
        else resolve_expected_review_verdict_filename(actor_policy)
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    report_md_path = output_dir / REPORT_MD_FILENAME
    verdict_json_path = output_dir / resolved_verdict
    payload_text = (
        json.dumps(aggregated["gerrit_review_payload"], indent=2, ensure_ascii=False)
        + "\n"
    )
    atomic_write_text(report_md_path, aggregated["markdown_report"])
    atomic_write_text(verdict_json_path, payload_text)
    if mirror_dir is not None and mirror_dir.resolve() != output_dir.resolve():
        mirror_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(mirror_dir / REPORT_MD_FILENAME, aggregated["markdown_report"])
        atomic_write_text(mirror_dir / resolved_verdict, payload_text)
    return report_md_path, verdict_json_path, resolved_verdict


__all__ = [
    "REPORT_MD_FILENAME",
    "generate_run_workflow_script",
    "shared_workflow_script_path",
    "write_review_swarm_verdict_artifacts",
    "write_static_workflow_script",
]
