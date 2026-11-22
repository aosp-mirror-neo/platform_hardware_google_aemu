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
"""Atomic writers for the Review Swarm report and `ActorPolicy` verdict JSON."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.actor_policy import (
    ActorPolicy,
    resolve_expected_review_verdict_filename,
)
from lib.path_utils import atomic_write_text

REPORT_MD_FILENAME: str = "review_swarm_report.md"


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
    "write_review_swarm_verdict_artifacts",
]
