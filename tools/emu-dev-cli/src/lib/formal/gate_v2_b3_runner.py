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
"""Async Path `B3` bounded retry loop with fail-closed termination."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Final

from lib.commit_provider_types import CommitFileProvider
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.gate_v2_artifact_types import SolverDispatchResult
from lib.formal.gate_v2_b3_handlers import (
    B3AttemptOutcome,
    B3RunnerDeps,
    handle_b3_anchored_proof,
    handle_b3_degraded_boundary,
    handle_b3_exemption_claim,
)
from lib.formal.gate_v2_context_and_audit import build_enclosing_file_context
from lib.formal.gate_v2_coordinator_types import SpecialistFileRequest
from lib.formal.gate_v2_disposition_builders import (
    build_counterexample_record,
    build_degraded_record,
)
from lib.formal.gate_v2_proposal_parser import parse_specialist_proposal
from lib.formal.gate_v2_result_types import FileCoordinationRecord
from lib.formal.state_surface_types import StateSurfaceFileDecision

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


def _attach_warnings(
    record: FileCoordinationRecord,
    warnings: list[str],
) -> FileCoordinationRecord:
    merged = tuple(dict.fromkeys((*warnings, *record.warnings)))
    if merged == record.warnings:
        return record
    return replace(record, warnings=merged)


async def run_b3_file_async(
    deps: B3RunnerDeps,
    *,
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
    parent_sha: str | None,
    dec: StateSurfaceFileDecision,
    diff_span: FileDiffLineSpans | None,
    prior_error: str,
    scratch_dir: Path | str | None,
) -> FileCoordinationRecord:
    """Executes bounded Path `B3` verification up to `max_formal_attempts`."""
    fp = dec.rel_path
    if deps.specialist is None:
        explicit = deps.config.allow_unverified_state_reason
        if explicit:
            return build_degraded_record(
                dec,
                explicit,
                deps.config.anchor_checker,
                warnings=(prior_error, ) if prior_error else (),
            )
        msg = prior_error or (
            f"{fp}: no B1 authoring receipt and no SpecialistRunner "
            "configured.")
        return FileCoordinationRecord(
            file_path=fp,
            resolution_path="advisory",
            disposition=None,
            verifier_self_modification=dec.verifier_self_modification,
            blocking_reasons=(msg, ),
        )

    ctx = await asyncio.to_thread(
        build_enclosing_file_context,
        commit_file_provider,
        commit_sha,
        diff_span,
        file_path=fp,
        old_path=dec.old_path,
        is_file_deletion=dec.is_file_deletion,
        radius=deps.config.context_window_radius,
        max_chars=deps.config.max_context_chars,
        max_blob_bytes=deps.config.max_blob_bytes,
    )
    max_att = deps.config.max_formal_attempts
    prev_err = prior_error
    last_was_boundary = False
    last_solver: SolverDispatchResult | None = None
    last_s2_reason = ""
    warnings: list[str] = list(ctx.hydration_warnings)
    accumulated_findings: list[str] = []

    for attempt in range(1, max_att + 1):
        last_was_boundary = False
        last_solver = None
        req = SpecialistFileRequest(
            commit_sha=commit_sha,
            parent_sha=parent_sha,
            file_decision=dec,
            diff_span=diff_span,
            enclosing_context=ctx,
            attempt_index=attempt,
            max_attempts=max_att,
            previous_error=prev_err,
            state_gate_mode=deps.config.state_gate_mode,
        )
        try:
            raw_prop = await asyncio.wait_for(
                deps.specialist.run(req),
                timeout=deps.config.timeouts.specialist_timeout_sec,
            )
            prop = parse_specialist_proposal(
                raw_prop,
                expected_file_path=fp,
                allow_pre_verified=False,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            prev_err = (f"{fp}: specialist timed out on attempt "
                        f"{attempt}/{max_att}.")
            warnings.append(prev_err)
            continue
        except Exception as exc:
            prev_err = (f"{fp}: specialist failed on attempt "
                        f"{attempt}/{max_att}: {type(exc).__name__}: {exc}")
            warnings.append(prev_err)
            continue

        accumulated_findings.extend(prop.blocking_findings)
        dedup_findings = tuple(dict.fromkeys(accumulated_findings))

        if prop.kind == "failed_counterexample":
            ce = (prop.counterexample_summary
                  or f"Specialist reported counterexample for {fp}.")
            return build_counterexample_record(
                dec=dec,
                engine=prop.engine,
                summary=ce,
                attempts_used=attempt,
                extra_blocking_findings=dedup_findings,
                warnings=warnings,
            )
        if prop.kind == "degraded_boundary":
            outcome = handle_b3_degraded_boundary(
                deps,
                dec=dec,
                prop=prop,
                attempt=attempt,
                blocking_findings=dedup_findings,
            )
        elif prop.kind == "exemption_claim":
            outcome = await handle_b3_exemption_claim(
                deps,
                commit_file_provider=commit_file_provider,
                commit_sha=commit_sha,
                dec=dec,
                diff_span=diff_span,
                enclosing=ctx,
                prop=prop,
                attempt=attempt,
                blocking_findings=dedup_findings,
            )
        else:
            outcome = await handle_b3_anchored_proof(
                deps,
                commit_file_provider=commit_file_provider,
                commit_sha=commit_sha,
                dec=dec,
                diff_span=diff_span,
                enclosing=ctx,
                prop=prop,
                attempt=attempt,
                max_att=max_att,
                scratch_dir=scratch_dir,
                blocking_findings=dedup_findings,
            )

        warnings.extend(outcome.warnings)
        last_solver = outcome.solver_result
        if outcome.stage2_reason:
            last_s2_reason = outcome.stage2_reason
        if outcome.is_boundary:
            last_was_boundary = True
        if outcome.record is not None:
            return _attach_warnings(outcome.record, warnings)
        prev_err = outcome.error

    final_findings = tuple(dict.fromkeys(accumulated_findings))
    if last_was_boundary:
        reason = (deps.config.allow_unverified_state_reason
                  or (last_solver.reason if last_solver is not None else "")
                  or prev_err
                  or f"solver exceeded max_formal_attempts={max_att}")
        return build_degraded_record(
            dec,
            reason,
            deps.config.anchor_checker,
            attempts_used=max_att,
            solver_result=last_solver,
            blocking_reasons=final_findings,
            warnings=warnings,
        )
    terminal_err = (prev_err
                    or f"{fp}: formal verification failed after {max_att} "
                    "attempts.")
    return FileCoordinationRecord(
        file_path=fp,
        resolution_path="B3",
        disposition=None,
        engine=(last_solver.engine if last_solver is not None else "none"),
        attempts_used=max_att,
        stage2_audit_reason=last_s2_reason,
        solver_result=last_solver,
        verifier_self_modification=dec.verifier_self_modification,
        blocking_reasons=tuple(dict.fromkeys((terminal_err, *final_findings))),
        warnings=tuple(warnings),
    )


__all__ = [
    "B3AttemptOutcome",
    "B3RunnerDeps",
    "run_b3_file_async",
]
