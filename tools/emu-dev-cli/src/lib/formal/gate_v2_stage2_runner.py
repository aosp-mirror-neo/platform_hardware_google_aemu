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
"""Async Stage-2 `ExemptionVerifier` runner, Path `B1`, and persistence."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
)
from lib.dependency_graph import MAX_DEP_HOPS, MAX_PACKAGE_SIBLINGS
from lib.formal.anchor_primitives import ProofMode
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.gate_v2_b1_resolver import resolve_b1_authoring_receipt
from lib.formal.gate_v2_context_and_audit import (
    build_enclosing_file_context,
    parse_stage2_audit_response,
)
from lib.formal.gate_v2_coordinator_primitives import (
    ProofPathKind,
    Stage2AuditKind,
)
from lib.formal.gate_v2_coordinator_types import (
    ExemptionVerifier,
    Stage2AuditRequest,
    Stage2AuditVerdict,
)
from lib.formal.gate_v2_request_types import PersistenceOptions
from lib.formal.gate_v2_result_types import (
    FileCoordinationRecord,
    FormalCoordinatorConfig,
    FormalCoordinatorResult,
)
from lib.formal.gate_v2_solver_protocols import (
    B1ProbeOptions,
    EnclosingFileContext,
)
from lib.formal.receipt_cache_io import save_commit_receipt
from lib.formal.receipt_history import record_direct_verified_receipt
from lib.formal.receipt_validator import ReceiptSoundnessValidator
from lib.formal.state_surface_types import StateSurfaceFileDecision

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


def _can_record_verified_history(
    config: FormalCoordinatorConfig,
    result: FormalCoordinatorResult,
    change_key: str,
) -> bool:
    """Returns True iff `result` may anchor `last_verified_formal_receipt`."""
    return (config.persist_history and bool(change_key.strip())
            and result.receipt.verified_mode != "advisory_unverified"
            and not result.receipt.would_block_under_enforce
            and result.receipt.blocking_finding_count == 0
            and not result.receipt.unaudited_scope_audit_files)


async def run_stage2_audit(
        exemption_verifier: ExemptionVerifier | None,
        *,
        timeout_sec: float,
        commit_sha: str,
        dec: StateSurfaceFileDecision,
        diff_span: FileDiffLineSpans | None,
        enclosing: EnclosingFileContext,
        audit_kind: Stage2AuditKind,
        source_path: ProofPathKind,
        proof_mode: ProofMode,
        is_constant_state_reset: bool = False,
        has_domain_restriction: bool = False,
        claimed_reason: str = "",
        anchors: Sequence[Any] = (),
) -> Stage2AuditVerdict:
    """Awaits Stage-2 `ExemptionVerifier`, failing closed on errors/timeouts."""
    if exemption_verifier is None:
        return Stage2AuditVerdict(
            file_path=dec.rel_path,
            verdict="reject_exemption",
            reason="ExemptionVerifier omitted; failing closed to "
            "reject_exemption.",
            approved=False,
            audit_kind=audit_kind,
            fail_closed_reason="EXEMPTION_VERIFIER_MISSING",
            schema_valid=False,
        )
    req = Stage2AuditRequest(
        file_path=dec.rel_path,
        commit_sha=commit_sha,
        audit_kind=audit_kind,
        source_path=source_path,
        file_decision=dec,
        diff_span=diff_span,
        enclosing_context=enclosing,
        proof_mode=proof_mode,
        is_constant_state_reset=is_constant_state_reset,
        has_domain_restriction=has_domain_restriction,
        claimed_reason=claimed_reason,
        anchors=tuple(anchors),
        verifier_self_modification=dec.verifier_self_modification,
    )
    try:
        raw = await asyncio.wait_for(
            exemption_verifier.verify(req),
            timeout=timeout_sec,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        return Stage2AuditVerdict(
            file_path=dec.rel_path,
            verdict="reject_exemption",
            reason=f"ExemptionVerifier timed out after {timeout_sec:.1f}s.",
            approved=False,
            audit_kind=audit_kind,
            fail_closed_reason="STAGE2_TIMEOUT",
            schema_valid=False,
        )
    except Exception as exc:
        return Stage2AuditVerdict(
            file_path=dec.rel_path,
            verdict="reject_exemption",
            reason=f"ExemptionVerifier raised {type(exc).__name__}: {exc}",
            approved=False,
            audit_kind=audit_kind,
            fail_closed_reason="STAGE2_ERROR",
            schema_valid=False,
        )
    return parse_stage2_audit_response(
        dec.rel_path,
        raw,
        audit_kind=audit_kind,
    )


async def resolve_b1_file_async(
    *,
    formal_cache_root: Path,
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
    dec: StateSurfaceFileDecision,
    diff_span: FileDiffLineSpans | None,
    config: FormalCoordinatorConfig,
    validator: ReceiptSoundnessValidator,
    exemption_verifier: ExemptionVerifier | None,
    has_specialist_fallback: bool,
) -> tuple[FileCoordinationRecord | None, str]:
    """Resolves Path `B1` authoring cache with symmetric Stage-2 scope audit."""
    probe_opts = B1ProbeOptions(
        validator=validator,
        engines=config.engines_search_order,
        max_hops=validator.max_hops,
        max_package_siblings=validator.max_package_siblings,
        max_blob_bytes=config.max_blob_bytes,
        trust_cached_scope_audit=config.trust_cached_scope_audit,
    )
    lookup = await asyncio.to_thread(
        resolve_b1_authoring_receipt,
        formal_cache_root,
        commit_file_provider,
        commit_sha,
        dec,
        diff_span=diff_span,
        options=probe_opts,
    )
    if not lookup.hit or lookup.authoring_receipt is None:
        return None, "; ".join(lookup.reject_reasons)
    auth = lookup.authoring_receipt
    if not lookup.requires_stage2_scope_audit:
        return FileCoordinationRecord(
            file_path=dec.rel_path,
            resolution_path="B1",
            disposition=auth.disposition,
            engine=auth.provenance.engine,
            stage2_audited=auth.requires_stage2_scope_audit,
            stage2_audit_kind=("scope_audit"
                               if auth.requires_stage2_scope_audit else None),
            stage2_audit_reason=auth.stage2_scope_audit_reason,
            verifier_self_modification=dec.verifier_self_modification,
            authoring_provenance=auth.provenance,
        ), ""
    ctx = await asyncio.to_thread(
        build_enclosing_file_context,
        commit_file_provider,
        commit_sha,
        diff_span,
        file_path=dec.rel_path,
        old_path=dec.old_path,
        is_file_deletion=dec.is_file_deletion,
        radius=config.context_window_radius,
        max_chars=config.max_context_chars,
        max_blob_bytes=config.max_blob_bytes,
    )
    verdict = await run_stage2_audit(
        exemption_verifier,
        timeout_sec=config.timeouts.exemption_timeout_sec,
        commit_sha=commit_sha,
        dec=dec,
        diff_span=diff_span,
        enclosing=ctx,
        audit_kind="scope_audit",
        source_path="B1",
        proof_mode=auth.disposition.proof_mode,
        is_constant_state_reset=auth.disposition.is_constant_state_reset,
        has_domain_restriction=auth.disposition.has_domain_restriction,
        claimed_reason="B1 cached authoring proof requires scope audit",
        anchors=auth.disposition.anchors,
    )
    if verdict.approved:
        return FileCoordinationRecord(
            file_path=dec.rel_path,
            resolution_path="B1",
            disposition=auth.disposition,
            engine=auth.provenance.engine,
            stage2_audited=True,
            stage2_audit_kind="scope_audit",
            stage2_audit_reason=verdict.reason,
            verifier_self_modification=dec.verifier_self_modification,
            authoring_provenance=auth.provenance,
        ), ""
    err = (f"B1 Stage-2 scope audit rejected for {dec.rel_path!r}: "
           f"{verdict.reason}")
    if not has_specialist_fallback:
        return FileCoordinationRecord(
            file_path=dec.rel_path,
            resolution_path="B1",
            disposition=None,
            engine=auth.provenance.engine,
            stage2_audited=False,
            stage2_audit_kind="scope_audit",
            stage2_audit_reason=verdict.reason,
            verifier_self_modification=dec.verifier_self_modification,
            blocking_reasons=(err, ),
        ), err
    return None, err


async def _stateful_dependency_paths(
    result: FormalCoordinatorResult,
    config: FormalCoordinatorConfig,
    commit_file_provider: CommitFileProvider,
    validator: ReceiptSoundnessValidator | None,
) -> frozenset[str]:
    """Resolves dependency paths anchoring `result`'s verified history.

    Raises:
        CommitFileProviderError: When the provider cannot resolve them.
    """
    covered_files = result.receipt.coverage_map.files
    if not covered_files:
        return frozenset()
    eff_hops = validator.max_hops if validator is not None else MAX_DEP_HOPS
    eff_sibs = (validator.max_package_siblings
                if validator is not None else MAX_PACKAGE_SIBLINGS)
    return await asyncio.to_thread(
        commit_file_provider.stateful_dependency_paths,
        result.commit_sha,
        covered_files,
        max_hops=eff_hops,
        max_package_siblings=eff_sibs,
        max_blob_bytes=config.max_blob_bytes,
    )


async def persist_coordinator_outputs_async(
    *,
    result: FormalCoordinatorResult,
    config: FormalCoordinatorConfig,
    commit_file_provider: CommitFileProvider,
    persistence: PersistenceOptions,
    validator: ReceiptSoundnessValidator | None = None,
) -> FormalCoordinatorResult:
    """Atomically saves commit receipt and history record in worker threads."""
    if persistence.swarm_cache_root is None or not config.persist_receipt:
        return result
    saved_path = await asyncio.to_thread(
        save_commit_receipt,
        persistence.swarm_cache_root,
        result.receipt,
        target_id=persistence.target_id,
        revision_id=persistence.revision_id,
        fsync=config.fsync,
    )
    history_rec = None
    extra_warnings: list[str] = []
    if _can_record_verified_history(config, result, persistence.change_key):
        try:
            dep_paths = await _stateful_dependency_paths(
                result, config, commit_file_provider, validator)
        except CommitFileProviderError as exc:
            extra_warnings.append(
                f"Skipped last_verified_formal_receipt anchoring for "
                f"{result.commit_sha[:12]}: failed resolving stateful "
                f"dependencies ({exc}).")
        else:
            history_rec = await asyncio.to_thread(
                record_direct_verified_receipt,
                persistence.change_key,
                persistence.swarm_cache_root,
                result.receipt,
                dep_paths,
                recorded_at=persistence.recorded_at or None,
                fsync=config.fsync,
            )
    merged_warnings = tuple(dict.fromkeys((*result.warnings, *extra_warnings)))
    return replace(
        result,
        receipt_path=str(saved_path),
        history_record=history_rec,
        warnings=merged_warnings,
    )


def persist_coordinator_outputs_sync(
        *,
        result: FormalCoordinatorResult,
        config: FormalCoordinatorConfig,
        persistence: PersistenceOptions,
        stateful_deps: Sequence[str] = (),
) -> FormalCoordinatorResult:
    """Synchronously writes receipt and history for `--aggregate-from`."""
    if persistence.swarm_cache_root is None or not config.persist_receipt:
        return result
    saved = save_commit_receipt(
        persistence.swarm_cache_root,
        result.receipt,
        target_id=persistence.target_id,
        revision_id=persistence.revision_id,
        fsync=config.fsync,
    )
    hist = None
    if _can_record_verified_history(config, result, persistence.change_key):
        hist = record_direct_verified_receipt(
            persistence.change_key,
            persistence.swarm_cache_root,
            result.receipt,
            stateful_deps,
            recorded_at=persistence.recorded_at or None,
            fsync=config.fsync,
        )
    return replace(result, receipt_path=str(saved), history_record=hist)


__all__ = [
    "persist_coordinator_outputs_async",
    "persist_coordinator_outputs_sync",
    "resolve_b1_file_async",
    "run_stage2_audit",
]
