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
"""CLI runner for `emu-dev-cli harness review-swarm`."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Dict, Optional

from commands.harness.review_swarm import prepare_review_swarm_bundle
from commands.harness.review_swarm_cli import attach_cli_aggregation
from commands.harness.upload_review_payload import format_run_workflow_call
from core.actor_policy import ActorPolicy
from lib.output import print_result


def run_harness_review_swarm(
    args: argparse.Namespace,
    *,
    render_output: bool = True,
    actor_policy: Optional[ActorPolicy] = None,
) -> Dict[str, Any]:
    """CLI handler for `emu-dev-cli harness review-swarm`."""
    json_mode = getattr(args, "json", False)
    target, cl = getattr(args, "target", None), getattr(args, "cl", None)
    commit = getattr(args, "commit", "HEAD") or "HEAD"
    mode = getattr(args, "mode", "workflow") or "workflow"
    repo_dir = Path(args.repo) if getattr(args, "repo", None) else None
    out_dir = (
        Path(args.output_dir) if getattr(args, "output_dir", None) else None
    )
    agg_from = getattr(args, "aggregate_from", None)
    force_full = bool(getattr(args, "full", False))
    target_desc = (cl or target or commit).split("?", 1)[0]
    stage_desc = f"prepare review swarm for '{target_desc}'"
    try:
        bundle = prepare_review_swarm_bundle(
            cl=cl,
            commit=commit,
            mode=mode,
            repo_dir=repo_dir,
            output_dir=out_dir,
            target=target,
            force_full=force_full,
            actor_policy=actor_policy,
        )
        run_workflow_call = format_run_workflow_call(
            bundle["workflow_script_path"],
            bundle["workflow_args"],
        )
        result_payload: Dict[str, Any] = {
            "status": "success",
            "action": "harness review-swarm",
            "summary": (
                f"Prepared {bundle['specialist_count']}-specialist "
                f"{bundle['review_scope']} review swarm "
                f"(round {bundle['round_number']}, {mode}) for "
                f"{bundle['target_type']} {bundle['target_id']} -> "
                f"{bundle['output_dir']} "
                f"(script: {bundle['workflow_script_path']})"
            ),
            "run_workflow_call": run_workflow_call,
            **bundle,
        }
        if agg_from:
            stage_desc = (
                f"aggregate specialist findings from '{agg_from}' for "
                f"'{target_desc}'"
            )
            attach_cli_aggregation(
                result_payload,
                agg_from,
                bundle.get("changed_lines_by_file") or {},
                actor_policy=actor_policy,
            )
        if render_output:
            print_result(result_payload, json_mode=json_mode)
        return result_payload
    except Exception as exc:
        err_payload = {
            "status": "error",
            "action": "harness review-swarm",
            "summary": (
                f"Failed to {stage_desc}: {exc}. Verify `--cl`/`--commit`, "
                "`--repo`, and `--aggregate-from` arguments and retry."
            ),
            "exit_code": 1,
        }
        if render_output:
            print_result(err_payload, json_mode=json_mode, is_error=True)
        return err_payload
