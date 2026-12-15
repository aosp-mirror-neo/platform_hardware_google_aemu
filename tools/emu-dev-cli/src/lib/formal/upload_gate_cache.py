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
"""Fast cached `formal_proof_receipt.json` loading and soundness validation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from core.errors import FormalGateError
from lib.commit_provider_types import CommitFileProvider, TreeDiffEntry
from lib.formal.anchor_primitives import UNSET, UnsetType
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.diff_token_normalizer import LanguageTokenNormalizer
from lib.formal.receipt_cache_io import load_commit_receipt
from lib.formal.receipt_schema import (
    B2CarryForwardDecision,
    FormalProofReceipt,
    ReceiptValidationIssue,
    ReceiptValidationResult,
    StateGateMode,
    normalize_git_oid,
    normalize_state_gate_mode,
)
from lib.formal.receipt_validator import (
    ENFORCE_ONLY_ISSUE_CODES,
    ReceiptSoundnessValidator,
)
from lib.formal.red_green_verdict import RedGreenVerdict
from lib.formal.upload_gate_blobs import (
    are_commit_blobs_mode_and_token_equivalent,
    is_b2_exemption_drift_token_equivalent,
    prepare_receipt_diff_and_uncovered,
)
from lib.formal.upload_gate_chain import resolve_expected_parent
from lib.formal.upload_gate_diff import verify_commit_boundary_preconditions
from lib.formal.upload_gate_results import CommitBoundaryCheckResult
from lib.formal.upload_gate_types import (
    CACHE_SECURITY_ERROR_CODES,
    UploadGatePolicy,
)


def _issue(code: str,
           msg: str,
           fix: str,
           det: Mapping[str, Any] | None = None) -> ReceiptValidationIssue:
    return ReceiptValidationIssue(code=code,
                                  message=msg,
                                  remediation=fix,
                                  details=det or {})


def _build_validator(policy: UploadGatePolicy) -> ReceiptSoundnessValidator:
    return ReceiptSoundnessValidator(
        anchor_checker=policy.anchor_checker,
        min_boundary_reason_len=policy.min_boundary_reason_len,
        check_origin_reachability=policy.check_origin_reachability,
        check_b2_dependency_parity=True,
        max_hops=policy.max_hops,
        max_package_siblings=policy.max_package_siblings,
        max_blob_bytes=policy.max_blob_bytes,
    )


def _replace_validation_issues(
    result: ReceiptValidationResult,
    issues: Sequence[ReceiptValidationIssue],
    gate_mode: StateGateMode,
    *,
    b2_decision: B2CarryForwardDecision | None = None,
) -> ReceiptValidationResult:
    """Recomputes `valid` / `enforce_allowed` from `issues` and `gate_mode`."""
    merged = tuple(issues)
    enforce_ok = not merged
    valid = (enforce_ok if gate_mode == "ENFORCE" else
             not [i for i in merged if i.code not in ENFORCE_ONLY_ISSUE_CODES])
    return replace(
        result,
        valid=valid,
        enforce_allowed=enforce_ok,
        issues=merged,
        b2_decision=(result.b2_decision
                     if b2_decision is None else b2_decision),
    )


def _load_b2_origin_for_validation(
    swarm_cache_root: Path,
    loaded: FormalProofReceipt,
    explicit_origin: FormalProofReceipt | None,
    *,
    max_receipt_bytes: int,
) -> tuple[FormalProofReceipt | None, ReceiptValidationIssue | None]:
    """Resolves `PS1` origin receipt for a carried receipt, failing closed."""
    b2 = loaded.b2_carry_forward
    if explicit_origin is not None or b2 is None:
        return explicit_origin, None
    orig_sha = b2.origin_baseline.origin_commit_sha
    try:
        resolved = load_commit_receipt(swarm_cache_root,
                                       orig_sha,
                                       max_bytes=max_receipt_bytes,
                                       strict=True)
    except FormalGateError as exc:
        if exc.error_code in CACHE_SECURITY_ERROR_CODES:
            raise
        fix = exc.remediation or "Restore or regenerate direct origin receipt."
        return None, _issue(
            "B2_ORIGIN_RECEIPT_INVALID",
            f"Direct origin receipt {orig_sha[:12]} invalid: {exc.message}",
            fix,
            {"origin_commit_sha": orig_sha, "cause_code": exc.error_code},
        )
    if resolved is None:
        return None, _issue(
            "B2_ORIGIN_RECEIPT_MISSING",
            f"Direct origin receipt {orig_sha[:12]} missing from cache.",
            "Restore direct origin receipt or re-run formal verification.",
            {"origin_commit_sha": orig_sha},
        )
    return resolved, None


_DEPENDENCY_ISSUE_CODES = frozenset({
    "B2_DEPENDENCY_DRIFT",
    "B2_DEPENDENCY_CHECK_ERROR",
})
_EXEMPTION_DRIFT_CODES = frozenset({
    "B2_ORIGIN_EXEMPTIONS_MISMATCH",
    "B2_ORIGIN_EXEMPTION_HUNKS_CHANGED",
    "B2_ORIGIN_EXEMPTION_CONTENT_CHANGED",
})


def _reconcile_dep_drift_issues(
    receipt: FormalProofReceipt,
    result: ReceiptValidationResult,
    *,
    commit_provider: CommitFileProvider,
    commit_sha: str,
    gate_mode: StateGateMode,
    max_tokenize_bytes: int,
    normalizer: LanguageTokenNormalizer | None,
) -> ReceiptValidationResult:
    """Allows B2 cached receipts whose dep OID drifted strictly via comments."""
    b2 = receipt.b2_carry_forward
    if not result.issues or b2 is None:
        return result
    orig_sha = b2.origin_baseline.origin_commit_sha
    kept: list[ReceiptValidationIssue] = []
    relaxed = False
    for issue in result.issues:
        raw_paths = issue.details.get("conflicting_paths")
        is_content_drift = (issue.code == "B2_DEPENDENCY_DRIFT" and
                            issue.details.get("drift_kind") == "content" and
                            bool(raw_paths) and
                            isinstance(raw_paths, (list, tuple)))
        if is_content_drift and are_commit_blobs_mode_and_token_equivalent(
                commit_provider,
                orig_sha,
                commit_sha,
                raw_paths,
                max_tokenize_bytes=max_tokenize_bytes,
                normalizer=normalizer,
        ):
            relaxed = True
            continue
        kept.append(issue)
    if not relaxed:
        return result
    # The validator disallows carry-forward only for dependency drift, so the
    # recorded decision is restored once no dependency issue is left, even
    # while unrelated issues (e.g. exemption drift reconciled next) remain.
    dependency_issue_left = any(
        issue.code in _DEPENDENCY_ISSUE_CODES for issue in kept)
    return _replace_validation_issues(
        result,
        kept,
        gate_mode,
        b2_decision=None if dependency_issue_left else b2.carry_decision,
    )


def _reconcile_exemption_drift_issues(
    receipt: FormalProofReceipt,
    origin: FormalProofReceipt | None,
    result: ReceiptValidationResult,
    *,
    commit_provider: CommitFileProvider,
    gate_mode: StateGateMode,
    policy: UploadGatePolicy,
    normalizer: LanguageTokenNormalizer | None,
) -> ReceiptValidationResult:
    """Allows B2 cached receipts whose exemptions only shifted with comments."""
    if not result.issues or receipt.b2_carry_forward is None or origin is None:
        return result
    drifted_files = {
        issue.file_path
        for issue in result.issues
        if issue.code in _EXEMPTION_DRIFT_CODES and issue.file_path
    }
    benign_files = {
        fp
        for fp in drifted_files
        if is_b2_exemption_drift_token_equivalent(
            receipt, origin, fp, commit_provider,
            max_tokenize_bytes=policy.max_tokenize_bytes,
            max_blob_bytes=policy.max_blob_bytes,
            normalizer=normalizer)
    }
    if not benign_files:
        return result
    kept = [
        issue for issue in result.issues
        if not (issue.code in _EXEMPTION_DRIFT_CODES and
                issue.file_path in benign_files)
    ]
    return _replace_validation_issues(result, kept, gate_mode)


def _append_live_boundary_issues(
    receipt: FormalProofReceipt,
    result: ReceiptValidationResult,
    *,
    commit_provider: CommitFileProvider,
    commit_sha: str,
    parent_sha: str | None | Literal[UnsetType.TOKEN] = UNSET,
    diff_entries: Sequence[TreeDiffEntry] | None,
    red_green_verdict: RedGreenVerdict | None,
    gate_mode: StateGateMode,
    policy: UploadGatePolicy,
) -> tuple[ReceiptValidationResult, CommitBoundaryCheckResult | None]:
    if receipt.verified_mode != "inconclusive_boundary":
        return result, None
    bcheck = verify_commit_boundary_preconditions(
        commit_provider,
        commit_sha,
        parent_sha=parent_sha,
        diff_entries=diff_entries,
        red_green_verdict=red_green_verdict,
        boundary_reason=receipt.boundary_reason,
        min_boundary_reason_len=policy.min_boundary_reason_len,
        detect_renames=policy.detect_renames,
    )
    extra: list[ReceiptValidationIssue] = []
    existing_codes = {i.code for i in result.issues}
    # On cache hits without a live RedGreenVerdict, trust a boundary evidence
    # SHA already pinned to this exact commit; live verdicts always override.
    has_pinned_sha = (receipt.boundary_evidence_commit_sha == commit_sha and
                      red_green_verdict is None)
    if (policy.require_boundary_evidence_under_enforce and
            receipt.has_commit_boundary_test_delta and
            not bcheck.has_test_delta and not bcheck.red_green_verdict_bound
            and not has_pinned_sha):
        extra.append(
            _issue(
                "MISSING_BOUNDARY_EVIDENCE",
                f"Cached receipt claimed test delta for {commit_sha[:12]}, "
                "but live parent(C)..C diff has no test files.",
                "Add a unit test delta in parent(C)..C or attach a GREEN "
                "RedGreenVerdict.",
            ))
    for issue in bcheck.blocking_issues(
            policy.require_boundary_evidence_under_enforce):
        if has_pinned_sha and issue.code == "MISSING_BOUNDARY_EVIDENCE":
            continue
        if issue.code not in existing_codes and all(
                e.code != issue.code for e in extra):
            extra.append(issue)
    if not extra:
        return result, bcheck
    return (_replace_validation_issues(result, result.issues + tuple(extra),
                                       gate_mode), bcheck)


def _validate_receipt_against_commit(
    loaded: FormalProofReceipt,
    *,
    clean_sha: str,
    expected_parent_sha: str | None | Literal[UnsetType.TOKEN],
    gate_mode: StateGateMode,
    commit_provider: CommitFileProvider | None,
    diff_entries: Sequence[TreeDiffEntry] | None,
    diffs_by_file: Mapping[str, FileDiffLineSpans] | None,
    resolved_origin: FormalProofReceipt | None,
    structural_issues: list[ReceiptValidationIssue],
    policy: UploadGatePolicy,
) -> tuple[ReceiptValidationResult, Sequence[TreeDiffEntry] | None,
           str | None | Literal[UnsetType.TOKEN], bool]:
    """Runs parent resolution, live diff screening, and soundness checks."""
    eff_parent, parent_issue = resolve_expected_parent(
        clean_sha, expected_parent_sha, commit_provider)
    eff_entries: Sequence[TreeDiffEntry] | None = diff_entries
    eff_diffs = diffs_by_file
    req_stateful: tuple[str, ...] | None = None
    diff_failed = False
    if parent_issue is not None:
        structural_issues.append(parent_issue)
        diff_failed = True
    else:
        base_for_diff = (loaded.parent_sha if isinstance(eff_parent, UnsetType)
                         else eff_parent)
        eff_entries, eff_diffs, req_stateful, diff_issue = (
            prepare_receipt_diff_and_uncovered(
                loaded,
                clean_sha=clean_sha,
                base_for_diff=base_for_diff,
                commit_provider=commit_provider,
                diff_entries=diff_entries,
                diffs_by_file=diffs_by_file,
                policy=policy,
            ))
        if diff_issue is not None:
            structural_issues.append(diff_issue)
            diff_failed = True
    res = _build_validator(policy).validate_receipt(
        loaded,
        expected_commit_sha=clean_sha,
        expected_parent_sha=eff_parent,
        state_gate_mode=gate_mode,
        required_stateful_files=req_stateful,
        diffs_by_file=eff_diffs,
        commit_provider=commit_provider,
        origin_receipt=resolved_origin,
        require_boundary_evidence_under_enforce=(
            policy.require_boundary_evidence_under_enforce),
    )
    if structural_issues:
        res = _replace_validation_issues(
            res, res.issues + tuple(structural_issues), gate_mode)
    return res, eff_entries, eff_parent, diff_failed


def validate_direct_origin_receipt(
    origin_receipt: FormalProofReceipt,
    *,
    commit_provider: CommitFileProvider,
    policy: UploadGatePolicy,
) -> ReceiptValidationResult:
    """Validates a direct `PS1` origin receipt against live Git objects."""
    res, _, _, _ = _validate_receipt_against_commit(
        origin_receipt,
        clean_sha=origin_receipt.commit_sha,
        expected_parent_sha=UNSET,
        gate_mode="ENFORCE",
        commit_provider=commit_provider,
        diff_entries=None,
        diffs_by_file=None,
        resolved_origin=None,
        structural_issues=[],
        policy=policy,
    )
    return res


def load_verified_upload_receipt(
    swarm_cache_root: Path,
    commit_sha: str,
    *,
    policy: UploadGatePolicy | None = None,
    expected_parent_sha: str | None | Literal[UnsetType.TOKEN] = UNSET,
    state_gate_mode: StateGateMode | None = None,
    commit_provider: CommitFileProvider | None = None,
    diff_entries: Sequence[TreeDiffEntry] | None = None,
    diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
    origin_receipt: FormalProofReceipt | None = None,
    red_green_verdict: RedGreenVerdict | None = None,
    normalizer: LanguageTokenNormalizer | None = None,
    revision_id: str = "",
    target_id: str | None = None,
) -> tuple[
        FormalProofReceipt | None,
        ReceiptValidationResult | None,
        CommitBoundaryCheckResult | None,
]:
    """Fast-path load & soundness check for `formal_proof_receipt.json`."""
    active = policy or UploadGatePolicy()
    clean_sha = normalize_git_oid(commit_sha, label="commit_sha")
    gate_mode = (active.state_gate_mode if state_gate_mode is None else
                 normalize_state_gate_mode(state_gate_mode,
                                           label="state_gate_mode"))
    loaded = load_commit_receipt(
        swarm_cache_root,
        clean_sha if target_id is None else target_id,
        revision_id=revision_id,
        max_bytes=active.max_receipt_bytes,
        strict=True,
    )
    if loaded is None:
        return None, None, None
    structural: list[ReceiptValidationIssue] = []
    resolved_origin, origin_issue = _load_b2_origin_for_validation(
        swarm_cache_root,
        loaded,
        origin_receipt,
        max_receipt_bytes=active.max_receipt_bytes,
    )
    if origin_issue is not None:
        structural.append(origin_issue)
    res, eff_entries, eff_parent, diff_failed = _validate_receipt_against_commit(
        loaded,
        clean_sha=clean_sha,
        expected_parent_sha=expected_parent_sha,
        gate_mode=gate_mode,
        commit_provider=commit_provider,
        diff_entries=diff_entries,
        diffs_by_file=diffs_by_file,
        resolved_origin=resolved_origin,
        structural_issues=structural,
        policy=active,
    )
    bcheck: CommitBoundaryCheckResult | None = None
    if commit_provider is not None:
        res = _reconcile_dep_drift_issues(
            loaded,
            res,
            commit_provider=commit_provider,
            commit_sha=clean_sha,
            gate_mode=gate_mode,
            max_tokenize_bytes=active.max_tokenize_bytes,
            normalizer=normalizer,
        )
        res = _reconcile_exemption_drift_issues(
            loaded,
            resolved_origin,
            res,
            commit_provider=commit_provider,
            gate_mode=gate_mode,
            policy=active,
            normalizer=normalizer,
        )
        if not diff_failed:
            res, bcheck = _append_live_boundary_issues(
                loaded,
                res,
                commit_provider=commit_provider,
                commit_sha=clean_sha,
                parent_sha=eff_parent,
                diff_entries=eff_entries,
                red_green_verdict=red_green_verdict,
                gate_mode=gate_mode,
                policy=active,
            )
    return loaded, res, bcheck


__all__ = [
    "load_verified_upload_receipt",
    "validate_direct_origin_receipt",
]
