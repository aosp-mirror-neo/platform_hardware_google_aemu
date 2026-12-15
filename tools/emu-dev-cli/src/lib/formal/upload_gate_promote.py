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
"""Atomic write-through `B2` promotion and `stateless_fast_skip` helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Final

from core.errors import FormalGateError
from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    TreeDiffEntry,
)
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal.diff_spans import parse_unified_diff
from lib.formal.manifest import check_formal_spec_hygiene
from lib.formal.receipt_b1_b2 import build_carried_forward_receipt
from lib.formal.receipt_cache_io import (
    load_commit_receipt,
    save_commit_receipt,
)
from lib.formal.receipt_codec import compute_receipt_sha256
from lib.formal.receipt_history import (
    advance_carried_forward_receipt,
    load_last_verified_formal_receipt,
)
from lib.formal.receipt_schema import (
    B2CarryForwardDecision,
    FormalProofReceipt,
    LastVerifiedFormalReceiptRecord,
    ReceiptValidationIssue,
)
from lib.formal.red_green_verdict import RedGreenVerdict
from lib.formal.upload_gate_blobs import resolve_stateful_deps
from lib.formal.upload_gate_diff import (
    make_hygiene_target,
    synthesize_unified_diff,
    verify_commit_boundary_preconditions,
)
from lib.formal.upload_gate_remap import remap_coverage_map_for_candidate
from lib.formal.upload_gate_results import (
    B2InterdiffEvaluation,
    CommitBoundaryCheckResult,
    CommitUploadCheckOutcome,
)
from lib.formal.upload_gate_types import (
    CACHE_SECURITY_ERROR_CODES,
    UploadGatePolicy,
)

_LOG = logging.getLogger(__name__)

# `advance_carried_forward_receipt` errors for a history that was cleared or
# re-anchored concurrently; the carried receipt itself is already cached.
_BENIGN_HISTORY_ADVANCE_ERRORS: Final[frozenset[str]] = frozenset({
    "MISSING_ORIGIN_HISTORY",
    "ORIGIN_BASELINE_MISMATCH",
})


@dataclass(frozen=True)
class B2OriginResolution:
    """Typed outcome of resolving the direct `PS1` origin receipt for `B2`."""

    direct_origin: FormalProofReceipt | None = None
    prior_hop_count: int = 0
    history_record: LastVerifiedFormalReceiptRecord | None = None
    blocking_issue: ReceiptValidationIssue | None = None
    error_code: str = ""
    failure_reason: str = ""


@dataclass(frozen=True)
class B2PromotionResult:
    """Typed outcome of remapping, validating, and caching a `B2` receipt."""

    carried_receipt: FormalProofReceipt | None = None
    written_path: Path | None = None
    boundary_check: CommitBoundaryCheckResult | None = None
    blocking_issue: ReceiptValidationIssue | None = None
    error_code: str = ""
    failure_reason: str = ""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _origin_failure(
    code: str,
    message: str,
    remediation: str,
    *,
    origin_commit_sha: str = "",
    prior_hop_count: int = 0,
    history_record: LastVerifiedFormalReceiptRecord | None = None,
) -> B2OriginResolution:
    det = {"origin_commit_sha": origin_commit_sha} if origin_commit_sha else {}
    issue = ReceiptValidationIssue(code=code, message=message,
                                   remediation=remediation, details=det)
    return B2OriginResolution(prior_hop_count=prior_hop_count,
                              history_record=history_record,
                              blocking_issue=issue, error_code=code,
                              failure_reason=message)


def _load_verified_direct_origin(
    swarm_cache_root: Path,
    *,
    origin_commit_sha: str,
    expected_receipt_sha256: str,
    prior_hop_count: int,
    max_receipt_bytes: int,
    history_record: LastVerifiedFormalReceiptRecord | None = None,
) -> B2OriginResolution:
    """Loads and hash-verifies the cached direct (`PS1`) origin receipt."""
    short = origin_commit_sha[:12]

    def _fail(code: str, msg: str, fix: str) -> B2OriginResolution:
        return _origin_failure(code, msg, fix,
                               origin_commit_sha=origin_commit_sha,
                               prior_hop_count=prior_hop_count,
                               history_record=history_record)

    try:
        loaded = load_commit_receipt(swarm_cache_root,
                                     origin_commit_sha,
                                     max_bytes=max_receipt_bytes,
                                     strict=True)
    except FormalGateError as exc:
        if exc.error_code in CACHE_SECURITY_ERROR_CODES:
            raise
        fix = exc.remediation or "Restore or regenerate direct origin receipt."
        return _fail("B2_ORIGIN_RECEIPT_INVALID",
                     f"Cached origin receipt {short} is invalid: {exc.message}",
                     fix)
    if loaded is None:
        return _fail("B2_ORIGIN_RECEIPT_MISSING",
                     f"Cached direct origin receipt for {short} is missing.",
                     "Restore the direct origin receipt or re-verify.")
    if loaded.b2_carry_forward is not None:
        return _fail("B2_ORIGIN_RECEIPT_NOT_DIRECT",
                     f"Cached origin receipt {short} is itself carried forward.",
                     "Restore the original direct B1/B3 origin receipt.")
    actual_hash = compute_receipt_sha256(loaded)
    if actual_hash != expected_receipt_sha256:
        return _fail(
            "B2_ORIGIN_RECEIPT_HASH_MISMATCH",
            f"Cached origin receipt {short} hash {actual_hash[:12]} != "
            f"expected {expected_receipt_sha256[:12]}.",
            "Re-run verification on origin commit.")
    return B2OriginResolution(
        direct_origin=loaded,
        prior_hop_count=prior_hop_count,
        history_record=history_record,
    )


def resolve_b2_origin_receipt(
    swarm_cache_root: Path,
    *,
    change_key: str | None = None,
    explicit_origin: FormalProofReceipt | None = None,
    max_receipt_bytes: int,
) -> B2OriginResolution:
    """Resolves the immutable direct origin (`PS1`) receipt for `B2`."""
    if explicit_origin is not None:
        prior = explicit_origin.b2_carry_forward
        if prior is None:
            return B2OriginResolution(direct_origin=explicit_origin)
        return _load_verified_direct_origin(
            swarm_cache_root,
            origin_commit_sha=prior.origin_baseline.origin_commit_sha,
            expected_receipt_sha256=prior.origin_receipt_sha256,
            prior_hop_count=prior.carry_decision.hop_count,
            max_receipt_bytes=max_receipt_bytes,
        )
    if not change_key:
        return B2OriginResolution()
    try:
        rec = load_last_verified_formal_receipt(
            change_key,
            swarm_cache_root,
            max_bytes=max_receipt_bytes,
            strict=True,
        )
    except FormalGateError as exc:
        if exc.error_code in CACHE_SECURITY_ERROR_CODES:
            raise
        return _origin_failure(
            exc.error_code or "INVALID_HISTORY_JSON",
            exc.message,
            exc.remediation or
            "Repair or clear corrupted receipt history and re-verify.",
        )
    if rec is None:
        return B2OriginResolution()
    return _load_verified_direct_origin(
        swarm_cache_root,
        origin_commit_sha=rec.origin_baseline.origin_commit_sha,
        expected_receipt_sha256=rec.origin_receipt_sha256,
        prior_hop_count=rec.carry_hop_count,
        max_receipt_bytes=max_receipt_bytes,
        history_record=rec,
    )


def _advance_history_best_effort(
    change_key: str,
    swarm_cache_root: Path,
    carried: FormalProofReceipt,
    *,
    origin_commit_sha: str,
    fsync: bool,
) -> None:
    """Advances the receipt history to `carried`; security errors propagate."""
    try:
        advance_carried_forward_receipt(
            change_key,
            swarm_cache_root,
            carried.commit_sha,
            expected_origin_commit_sha=origin_commit_sha,
            recorded_at=carried.recorded_at,
            fsync=fsync,
        )
    except FormalGateError as exc:
        if exc.error_code not in _BENIGN_HISTORY_ADVANCE_ERRORS:
            raise
        _LOG.warning("Skipped receipt history advance for %s: [%s] %s",
                     change_key, exc.error_code, exc.message)
    except OSError as exc:
        _LOG.warning("Unable to advance receipt history for %s: %s",
                     change_key, exc)


def promote_and_cache_b2_receipt(
    direct_origin: FormalProofReceipt,
    b2_eval: B2InterdiffEvaluation,
    *,
    swarm_cache_root: Path,
    commit_provider: CommitFileProvider,
    candidate_entries: Sequence[TreeDiffEntry],
    origin_stateful_deps: frozenset[str],
    prior_hop_count: int,
    policy: UploadGatePolicy,
    change_key: str | None = None,
    has_history_record: bool = False,
    red_green_verdict: RedGreenVerdict | None = None,
    revision_id: str = "",
) -> B2PromotionResult:
    """Remaps anchors onto `candidate`, promotes `B2` receipt, writes cache."""
    cand_sha = b2_eval.candidate_commit_sha
    cand_par = b2_eval.candidate_parent_sha
    cand_diff_text = synthesize_unified_diff(
        commit_provider,
        cand_par,
        cand_sha,
        candidate_entries,
        max_bytes=policy.max_blob_bytes,
        only_paths=direct_origin.coverage_map.files,
    )
    cand_diffs = (parse_unified_diff(cand_diff_text)
                  if cand_diff_text.strip() else {})
    remap = remap_coverage_map_for_candidate(
        direct_origin,
        b2_eval,
        commit_provider=commit_provider,
        candidate_diffs_by_file=cand_diffs,
        anchor_checker=policy.anchor_checker,
        max_blob_bytes=policy.max_blob_bytes,
    )
    if remap.coverage_map is None:
        return B2PromotionResult(
            error_code="B2_ANCHOR_REMAP_FAILED",
            failure_reason=remap.failure_reason,
        )
    agg_mode = (remap.coverage_map.aggregate_mode()
                if len(remap.coverage_map) > 0 else direct_origin.verified_mode)
    bcheck: CommitBoundaryCheckResult | None = None
    has_delta = False
    ev_sha: str | None = None
    if agg_mode == "inconclusive_boundary":
        bcheck = verify_commit_boundary_preconditions(
            commit_provider,
            cand_sha,
            parent_sha=cand_par,
            diff_entries=candidate_entries,
            red_green_verdict=red_green_verdict,
            boundary_reason=direct_origin.boundary_reason,
            min_boundary_reason_len=policy.min_boundary_reason_len,
            detect_renames=policy.detect_renames,
        )
        blocking = bcheck.blocking_issues(
            policy.require_boundary_evidence_under_enforce)
        if blocking:
            return B2PromotionResult(
                boundary_check=bcheck,
                blocking_issue=blocking[0],
                error_code=blocking[0].code,
                failure_reason="; ".join(i.message for i in blocking),
            )
        has_delta = bcheck.has_test_delta
        ev_sha = bcheck.boundary_evidence_commit_sha
    next_hop = max(1, prior_hop_count + 1)
    decision = B2CarryForwardDecision(
        allowed=True,
        origin_parent_sha=direct_origin.parent_sha,
        candidate_parent_sha=cand_par,
        hop_count=next_hop,
    )
    carried = build_carried_forward_receipt(
        direct_origin,
        candidate_commit_sha=cand_sha,
        candidate_parent_sha=cand_par,
        remapped_coverage_map=remap.coverage_map,
        origin_stateful_deps=origin_stateful_deps - {DEP_CAP_EXCEEDED},
        carry_decision=decision,
        patch_id=b2_eval.candidate_patch_id,
        recorded_at=_utc_now_iso(),
        has_commit_boundary_test_delta=has_delta,
        boundary_evidence_commit_sha=ev_sha,
        would_block_under_enforce=False,
    )
    written_path: Path | None = None
    if policy.allow_write_through:
        try:
            written_path = save_commit_receipt(
                swarm_cache_root,
                carried,
                revision_id=revision_id,
                fsync=policy.fsync,
            )
        except OSError:
            # Best-effort cache write: allow verified commits on unwritable
            # caches while still propagating FormalGateError (e.g. symlinks).
            written_path = None
    if written_path is not None and change_key and has_history_record:
        _advance_history_best_effort(
            change_key,
            swarm_cache_root,
            carried,
            origin_commit_sha=direct_origin.commit_sha,
            fsync=policy.fsync,
        )
    return B2PromotionResult(
        carried_receipt=carried,
        written_path=written_path,
        boundary_check=bcheck,
    )


def persist_stateless_fast_skip_receipt(
    swarm_cache_root: Path,
    commit_sha: str,
    parent_sha: str | None,
    *,
    policy: UploadGatePolicy,
    change_key: str = "",
    revision_id: str = "",
) -> tuple[FormalProofReceipt, Path | None]:
    """Creates (and optionally persists) a `stateless_fast_skip` marker."""
    receipt = FormalProofReceipt(
        commit_sha=commit_sha,
        parent_sha=parent_sha,
        verified_mode="stateless_fast_skip",
        would_block_under_enforce=False,
        change_key=change_key,
        recorded_at=_utc_now_iso(),
    )
    written: Path | None = None
    if policy.allow_write_through and policy.write_stateless_markers:
        try:
            written = save_commit_receipt(
                swarm_cache_root,
                receipt,
                revision_id=revision_id,
                fsync=policy.fsync,
            )
        except OSError:
            # Best-effort marker write; security FormalGateErrors propagate.
            written = None
    return receipt, written


def run_commit_spec_hygiene(
    commit_provider: CommitFileProvider,
    clean_sha: str,
    parent_sha: str | None,
) -> CommitUploadCheckOutcome | None:
    """Runs `check_formal_spec_hygiene`, returning a blocked outcome or None."""
    hyg_provider, hyg_base = make_hygiene_target(commit_provider, clean_sha,
                                                 parent_sha)
    try:
        hyg = check_formal_spec_hygiene(hyg_provider, hyg_base, clean_sha)
    except (CommitFileProviderError, FormalGateError) as exc:
        return CommitUploadCheckOutcome(
            commit_sha=clean_sha,
            parent_sha=parent_sha,
            passed=False,
            status="blocked",
            hygiene_ok=False,
            hygiene_violations=(exc.message,),
            error_code="FORMAL_SPEC_HYGIENE_ERROR",
            message=exc.message,
            remediation="Fix verification_manifest.json or remove stray specs.",
        )
    if hyg.ok:
        return None
    return CommitUploadCheckOutcome(
        commit_sha=clean_sha,
        parent_sha=parent_sha,
        passed=False,
        status="blocked",
        hygiene_ok=False,
        hygiene_violations=hyg.violations,
        stray_spec_paths=hyg.stray_spec_paths,
        error_code="FORMAL_SPEC_HYGIENE_ERROR",
        message="; ".join(hyg.violations),
        remediation="Register every non-empty formal spec in "
        "docs/verification/verification_manifest.json or remove stray specs.",
    )


def compute_origin_deps(
    provider: CommitFileProvider,
    direct_origin: FormalProofReceipt,
    policy: UploadGatePolicy,
) -> frozenset[str]:
    """Resolves `origin_stateful_deps` at the origin commit.

    Always recomputed from `provider`: dependency sets recorded in the receipt
    history or a carried baseline are unauthenticated and may omit real deps.
    """
    return resolve_stateful_deps(
        provider,
        direct_origin.commit_sha,
        direct_origin.coverage_map.files,
        policy,
    )


__all__ = [
    "B2OriginResolution",
    "B2PromotionResult",
    "compute_origin_deps",
    "persist_stateless_fast_skip_receipt",
    "promote_and_cache_b2_receipt",
    "resolve_b2_origin_receipt",
    "run_commit_spec_hygiene",
]
