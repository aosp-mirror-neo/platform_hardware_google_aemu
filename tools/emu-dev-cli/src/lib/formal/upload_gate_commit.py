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
"""Single-commit linear upload-gate verifier with hygiene, cache & `B2`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from core.actor_policy import ActorPolicy
from core.errors import FormalGateError
from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    TreeDiffEntry,
)
from lib.formal.receipt_cache_io import resolve_commit_receipt_path
from lib.formal.receipt_schema import (
    FormalProofReceipt,
    StateGateMode,
    normalize_state_gate_mode,
)
from lib.formal.red_green_verdict import RedGreenVerdict
from lib.formal.state_surface import analyze_state_surface
from lib.formal.upload_gate_b2 import B2InterdiffGate
from lib.formal.upload_gate_cache import (
    load_verified_upload_receipt,
    validate_direct_origin_receipt,
)
from lib.formal.upload_gate_chain import (
    extract_change_key_from_message,
    list_commit_diff_entries,
    resolve_commit_oid,
    resolve_single_parent_oid,
)
from lib.formal.upload_gate_diff import synthesize_unified_diff
from lib.formal.upload_gate_promote import (
    compute_origin_deps,
    persist_stateless_fast_skip_receipt,
    promote_and_cache_b2_receipt,
    resolve_b2_origin_receipt,
    run_commit_spec_hygiene,
)
from lib.formal.upload_gate_results import (
    B2InterdiffEvaluation,
    CommitUploadCheckOutcome,
)
from lib.formal.upload_gate_types import (
    CACHE_SECURITY_ERROR_CODES,
    UploadGateCollaborators,
    UploadGatePolicy,
)

SWARM_REMEDIATION: Final[str] = (
    "Run the formal state verification gate (`review-swarm`) against the "
    "exact commit SHA to record `formal_proof_receipt.json`.")


@dataclass(frozen=True)
class _CommitCheckContext:
    """Shared resolved commit metadata passed across the 3 linear stages."""

    commit_provider: CommitFileProvider
    swarm_cache_root: Path
    clean_sha: str
    parent_sha: str | None
    receipt_path_str: str
    entries: Sequence[TreeDiffEntry]
    rg_verdict: RedGreenVerdict | None
    policy: UploadGatePolicy
    collaborators: UploadGateCollaborators
    revision_id: str

    def outcome(self, **kwargs: Any) -> CommitUploadCheckOutcome:
        return CommitUploadCheckOutcome(commit_sha=self.clean_sha,
                                        parent_sha=self.parent_sha,
                                        **kwargs)


def resolve_effective_policy(
    policy: UploadGatePolicy | None,
    *,
    actor_policy: ActorPolicy | None,
    state_gate_mode: StateGateMode | None,
) -> UploadGatePolicy:
    """Computes the effective `UploadGatePolicy` gate mode.

    `actor_policy` and `state_gate_mode` join on the restrict-only lattice
    `ADVISORY < ENFORCE`: either may narrow the gate to `ENFORCE`, neither may
    weaken the other. Without both, `policy.state_gate_mode` applies.
    """
    base = policy or UploadGatePolicy()
    requested: list[StateGateMode] = []
    if actor_policy is not None:
        if not isinstance(actor_policy, ActorPolicy):
            raise TypeError(
                f"Expected ActorPolicy, got {type(actor_policy).__name__}.")
        requested.append(
            normalize_state_gate_mode(actor_policy.state_gate_mode.value,
                                      label="actor_policy.state_gate_mode"))
    if state_gate_mode is not None:
        requested.append(
            normalize_state_gate_mode(state_gate_mode,
                                      label="state_gate_mode"))
    if not requested:
        return base
    joined: StateGateMode = "ENFORCE" if "ENFORCE" in requested else "ADVISORY"
    return replace(base, state_gate_mode=joined)


def _evaluate_cached_receipt(
    ctx: _CommitCheckContext,
) -> CommitUploadCheckOutcome | None:
    """Stage 1: evaluates an existing cached receipt, or returns None."""
    gate_mode = ctx.policy.state_gate_mode
    try:
        cached, val_res, bcheck = load_verified_upload_receipt(
            ctx.swarm_cache_root,
            ctx.clean_sha,
            policy=ctx.policy,
            expected_parent_sha=ctx.parent_sha,
            state_gate_mode=gate_mode,
            commit_provider=ctx.commit_provider,
            diff_entries=ctx.entries,
            red_green_verdict=ctx.rg_verdict,
            normalizer=ctx.collaborators.normalizer,
            revision_id=ctx.revision_id,
        )
    except FormalGateError as exc:
        if exc.error_code in CACHE_SECURITY_ERROR_CODES:
            raise
        if gate_mode == "ENFORCE":
            return ctx.outcome(
                passed=False,
                status="blocked",
                receipt_path_used=ctx.receipt_path_str,
                error_code=exc.error_code or "INVALID_RECEIPT_JSON",
                message=exc.message,
                remediation=exc.remediation or SWARM_REMEDIATION,
            )
        return None
    if cached is None or val_res is None:
        return None
    base_kw = {
        "verified_mode": cached.verified_mode,
        "receipt": cached,
        "receipt_path_used": ctx.receipt_path_str,
        "validation_result": val_res,
        "boundary_check": bcheck,
    }
    if gate_mode == "ENFORCE" and val_res.enforce_allowed:
        return ctx.outcome(
            passed=True,
            status="cached_verified",
            message=f"Verified cached receipt ({cached.verified_mode}).",
            **base_kw,
        )
    if gate_mode == "ADVISORY" and val_res.valid:
        ok_enf = val_res.enforce_allowed
        return ctx.outcome(
            passed=True,
            status=("cached_verified" if ok_enf else "advisory_skipped"),
            message=(f"Verified cached receipt ({cached.verified_mode})."
                     if ok_enf else "Advisory receipt in ADVISORY mode."),
            **base_kw,
        )
    first = val_res.issues[0] if val_res.issues else None
    return ctx.outcome(
        passed=False,
        status="blocked",
        error_code=first.code if first else "INVALID_CACHED_RECEIPT",
        message=("; ".join(i.message for i in val_res.issues) or
                 "Cached receipt failed soundness validation."),
        remediation=first.remediation if first else SWARM_REMEDIATION,
        **base_kw,
    )


def _attempt_b2_carry_forward(
    ctx: _CommitCheckContext,
    *,
    eff_key: str | None,
    origin_receipt: FormalProofReceipt | None,
    b2_gate: B2InterdiffGate | None,
    candidate_patch_id: str,
) -> tuple[CommitUploadCheckOutcome | None, B2InterdiffEvaluation | None, str]:
    """Stage 2: attempts `B2` interdiff carry-forward and promotion."""
    origin_res = resolve_b2_origin_receipt(
        ctx.swarm_cache_root,
        change_key=eff_key,
        explicit_origin=origin_receipt,
        max_receipt_bytes=ctx.policy.max_receipt_bytes,
    )
    direct_origin = origin_res.direct_origin
    if direct_origin is None:
        return None, None, origin_res.failure_reason
    if direct_origin.commit_sha == ctx.clean_sha:
        return None, None, ""
    gate = b2_gate or B2InterdiffGate(normalizer=ctx.collaborators.normalizer)
    try:
        origin_deps = compute_origin_deps(
            ctx.commit_provider,
            direct_origin,
            ctx.policy,
        )
    except CommitFileProviderError as exc:
        return None, None, exc.message
    b2_eval = gate.evaluate(
        direct_origin,
        commit_provider=ctx.commit_provider,
        candidate_commit_sha=ctx.clean_sha,
        candidate_parent_sha=ctx.parent_sha,
        origin_stateful_deps=origin_deps,
        candidate_patch_id=candidate_patch_id,
        policy=ctx.policy,
        alpha_rename_verifier=ctx.collaborators.alpha_rename_verifier,
        candidate_diff_entries=ctx.entries,
        prior_hop_count=origin_res.prior_hop_count,
    )
    if not b2_eval.allowed:
        return None, b2_eval, b2_eval.decision.invalidation_reason
    origin_val = validate_direct_origin_receipt(
        direct_origin,
        commit_provider=ctx.commit_provider,
        policy=ctx.policy,
    )
    if not origin_val.enforce_allowed:
        why = "; ".join(i.message for i in origin_val.issues) or (
            "Direct origin receipt failed soundness validation.")
        return None, b2_eval, f"Origin receipt invalid: {why}"
    promo = promote_and_cache_b2_receipt(
        direct_origin,
        b2_eval,
        swarm_cache_root=ctx.swarm_cache_root,
        commit_provider=ctx.commit_provider,
        candidate_entries=ctx.entries,
        origin_stateful_deps=origin_deps,
        prior_hop_count=origin_res.prior_hop_count,
        policy=ctx.policy,
        change_key=eff_key,
        has_history_record=(origin_res.history_record is not None),
        red_green_verdict=ctx.rg_verdict,
        revision_id=ctx.revision_id,
    )
    if promo.carried_receipt is not None:
        carried = promo.carried_receipt
        b2_p = carried.b2_carry_forward
        hop_n = b2_p.carry_decision.hop_count if b2_p else 1
        return (
            ctx.outcome(
                passed=True,
                status="b2_carried_forward",
                verified_mode=carried.verified_mode,
                receipt=carried,
                receipt_path_used=str(promo.written_path or
                                      ctx.receipt_path_str),
                wrote_through_receipt=promo.written_path is not None,
                b2_evaluation=b2_eval,
                boundary_check=promo.boundary_check,
                message=(f"B2 carried forward from "
                         f"{direct_origin.commit_sha[:12]} (hop {hop_n})."),
            ),
            b2_eval,
            "",
        )
    if (promo.blocking_issue is not None and promo.boundary_check is not None
            and ctx.policy.state_gate_mode == "ENFORCE"):
        return (
            ctx.outcome(
                passed=False,
                status="blocked",
                b2_evaluation=b2_eval,
                boundary_check=promo.boundary_check,
                error_code=promo.error_code or promo.blocking_issue.code,
                message=promo.failure_reason,
                remediation=promo.blocking_issue.remediation,
            ),
            b2_eval,
            promo.failure_reason,
        )
    return None, b2_eval, promo.failure_reason


def _evaluate_stateless_or_block(
    ctx: _CommitCheckContext,
    *,
    eff_key: str | None,
    b2_eval: B2InterdiffEvaluation | None,
    b2_err: str,
) -> CommitUploadCheckOutcome:
    """Stage 3: runs Stage-A state-surface screening and fast-skips or blocks."""
    raw_diff = (None if ctx.collaborators.diff_text_provider is None else
                ctx.collaborators.diff_text_provider(ctx.parent_sha,
                                                     ctx.clean_sha))
    if raw_diff is None:
        raw_diff = synthesize_unified_diff(
            ctx.commit_provider,
            ctx.parent_sha,
            ctx.clean_sha,
            ctx.entries,
            max_bytes=ctx.policy.max_tokenize_bytes,
        )
    verdict = analyze_state_surface(
        raw_diff,
        commit_file_provider=ctx.commit_provider,
        commit_sha=ctx.clean_sha,
        boundary=ctx.policy.boundary,
        max_tokenize_bytes=ctx.policy.max_tokenize_bytes,
    )
    if not verdict.requires_formal_receipt:
        marker, m_path = persist_stateless_fast_skip_receipt(
            ctx.swarm_cache_root,
            ctx.clean_sha,
            ctx.parent_sha,
            policy=ctx.policy,
            change_key=eff_key or "",
            revision_id=ctx.revision_id,
        )
        return ctx.outcome(
            passed=True,
            status="stateless_fast_skip",
            verified_mode="stateless_fast_skip",
            receipt=marker,
            receipt_path_used=str(m_path or ""),
            wrote_through_receipt=m_path is not None,
            b2_evaluation=b2_eval,
            state_surface_verdict=verdict,
            message="No stateful delta; stateless_fast_skip verified.",
        )
    files_label = ", ".join(sorted(verdict.stateful_files))
    msg = (f"Missing verified formal_proof_receipt.json for "
           f"{ctx.clean_sha[:12]} touching stateful file(s): {files_label}.")
    if b2_err:
        msg = f"{msg} B2 rejected: {b2_err}"
    is_adv = ctx.policy.state_gate_mode == "ADVISORY"
    err_code = ("MISSING_FORMAL_PROOF_RECEIPT" if is_adv else
                (b2_eval.error_code if
                 (b2_eval is not None and not b2_eval.allowed and
                  b2_eval.error_code) else "MISSING_FORMAL_PROOF_RECEIPT"))
    return ctx.outcome(
        passed=is_adv,
        status=("advisory_skipped" if is_adv else "blocked"),
        verified_mode=("advisory_unverified" if is_adv else None),
        b2_evaluation=b2_eval,
        state_surface_verdict=verdict,
        error_code=err_code,
        message=msg,
        remediation=SWARM_REMEDIATION,
    )


def verify_commit_upload_receipt(
    commit_provider: CommitFileProvider,
    commit_sha: str,
    *,
    swarm_cache_root: Path,
    actor_policy: ActorPolicy | None = None,
    state_gate_mode: StateGateMode | None = None,
    policy: UploadGatePolicy | None = None,
    change_key: str | None = None,
    origin_receipt: FormalProofReceipt | None = None,
    collaborators: UploadGateCollaborators | None = None,
    b2_gate: B2InterdiffGate | None = None,
    candidate_patch_id: str = "",
    revision_id: str = "",
    enforce_hygiene: bool = True,
) -> CommitUploadCheckOutcome:
    """Verifies a single linear commit via hygiene, cache, `B2`, and Stage A."""
    eff_policy = resolve_effective_policy(policy,
                                          actor_policy=actor_policy,
                                          state_gate_mode=state_gate_mode)
    collab = collaborators or UploadGateCollaborators()
    clean_sha = resolve_commit_oid(commit_provider, commit_sha)
    parent_sha = resolve_single_parent_oid(commit_provider, clean_sha)
    if enforce_hygiene:
        hyg_fail = run_commit_spec_hygiene(commit_provider, clean_sha,
                                           parent_sha)
        if hyg_fail is not None:
            return hyg_fail

    entries = list_commit_diff_entries(commit_provider,
                                       clean_sha,
                                       parent_sha,
                                       detect_renames=eff_policy.detect_renames)
    ctx = _CommitCheckContext(
        commit_provider=commit_provider,
        swarm_cache_root=swarm_cache_root,
        clean_sha=clean_sha,
        parent_sha=parent_sha,
        receipt_path_str=str(
            resolve_commit_receipt_path(swarm_cache_root,
                                        clean_sha,
                                        revision_id=revision_id)),
        entries=entries,
        rg_verdict=(None if collab.red_green_provider is None else
                    collab.red_green_provider(clean_sha)),
        policy=eff_policy,
        collaborators=collab,
        revision_id=revision_id,
    )
    cached_outcome = _evaluate_cached_receipt(ctx)
    if cached_outcome is not None:
        return cached_outcome

    eff_key = change_key
    if eff_key is None and collab.commit_message_provider is not None:
        eff_key = extract_change_key_from_message(
            collab.commit_message_provider(clean_sha))
    b2_outcome, b2_eval, b2_err = _attempt_b2_carry_forward(
        ctx,
        eff_key=eff_key,
        origin_receipt=origin_receipt,
        b2_gate=b2_gate,
        candidate_patch_id=candidate_patch_id,
    )
    if b2_outcome is not None:
        return b2_outcome

    return _evaluate_stateless_or_block(ctx,
                                        eff_key=eff_key,
                                        b2_eval=b2_eval,
                                        b2_err=b2_err)


__all__ = [
    "SWARM_REMEDIATION",
    "resolve_effective_policy",
    "verify_commit_upload_receipt",
]
