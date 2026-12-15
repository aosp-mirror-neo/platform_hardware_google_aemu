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
"""`CommitFileProvider`-backed `ReceiptSoundnessValidator` for B1/B2/B3."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
)
from lib.dependency_graph import MAX_DEP_HOPS, MAX_PACKAGE_SIBLINGS
from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import (
    FormalGateError,
    UNSET,
    UnsetType,
    normalize_relative_path,
    require_bool,
    require_int,
)
from lib.formal.anchor_types import StatefulHunkSpan
from lib.formal.coverage_map_types import AnchorCheckResult
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.receipt_b1_b2 import compute_authoring_file_provenance
from lib.formal.receipt_b2_validator import (
    B2ValidationPolicy,
    anchor_violations_to_issues,
    check_authoring_provenance_live,
    validate_b2_provenance,
)
from lib.formal.receipt_codec import compute_receipt_sha256
from lib.formal.receipt_primitives import (
    MIN_BOUNDARY_REASON_LEN,
    StateGateMode,
    normalize_git_oid,
    normalize_optional_git_oid,
    normalize_state_gate_mode,
)
from lib.formal.receipt_provenance_types import B2CarryForwardDecision
from lib.formal.receipt_result_types import (
    ReceiptValidationIssue,
    ReceiptValidationResult,
)
from lib.formal.receipt_types import AuthoringFileReceipt, FormalProofReceipt

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)

# Policy-only issues block `ENFORCE` (`enforce_allowed=False`) without marking
# structurally sound `ADVISORY` receipts corrupted.
ENFORCE_ONLY_ISSUE_CODES: Final[frozenset[str]] = frozenset({
    "ADVISORY_UNVERIFIED_REJECTED",
    "B2_ORIGIN_RECEIPT_REQUIRED",
    "BLOCKING_FINDINGS_PRESENT",
    "BOUNDARY_REASON_TOO_SHORT",
    "COMMIT_PROVIDER_REQUIRED",
    "MISSING_BOUNDARY_EVIDENCE",
    "UNAUDITED_STAGE2_SCOPE_REQUIRED",
    "WOULD_BLOCK_UNDER_ENFORCE",
})


def _check_policy_header_fields(
    receipt: FormalProofReceipt,
    *,
    exp_sha: str,
    expected_parent_sha: str | None | Literal[UnsetType.TOKEN],
    min_boundary_reason_len: int,
    require_boundary_evidence: bool,
    issues: list[ReceiptValidationIssue],
) -> None:
    if receipt.commit_sha != exp_sha:
        issues.append(
            ReceiptValidationIssue(
                code="COMMIT_SHA_MISMATCH",
                message=(f"Receipt commit_sha {receipt.commit_sha} != "
                         f"expected {exp_sha}."),
                remediation="Re-run verification for exact 40/64-char OID.",
            ))
    if not isinstance(expected_parent_sha, UnsetType):
        exp_par = normalize_optional_git_oid(expected_parent_sha,
                                             label="expected_parent_sha")
        if receipt.parent_sha != exp_par:
            issues.append(
                ReceiptValidationIssue(
                    code="PARENT_SHA_MISMATCH",
                    message=(f"Receipt parent_sha {receipt.parent_sha!r} != "
                             f"expected {exp_par!r}."),
                    remediation="Re-verify after amend or rebase.",
                ))
    if receipt.verified_mode == "advisory_unverified":
        issues.append(
            ReceiptValidationIssue(
                code="ADVISORY_UNVERIFIED_REJECTED",
                message="Cached 'advisory_unverified' receipt rejected "
                "under ENFORCE.",
                remediation="Run formal verification to produce a receipt.",
            ))
    if receipt.would_block_under_enforce:
        issues.append(
            ReceiptValidationIssue(
                code="WOULD_BLOCK_UNDER_ENFORCE",
                message="Receipt is marked would_block_under_enforce=True.",
                remediation="Resolve blocking findings or verify proof.",
            ))
    if receipt.blocking_finding_count > 0:
        issues.append(
            ReceiptValidationIssue(
                code="BLOCKING_FINDINGS_PRESENT",
                message=(f"Receipt records {receipt.blocking_finding_count} "
                         "blocking finding(s)."),
                remediation="Address blocking findings and re-run swarm.",
            ))
    for fp in receipt.unaudited_scope_audit_files:
        issues.append(
            ReceiptValidationIssue(
                code="UNAUDITED_STAGE2_SCOPE_REQUIRED",
                file_path=fp,
                message=(f"File {fp!r} requires Stage-2 ExemptionVerifier "
                         "scope audit (constant reset or domain restriction)."),
                remediation="Complete Stage-2 scope audit before upload.",
            ))
    if receipt.verified_mode != "inconclusive_boundary":
        return
    if len(receipt.boundary_reason) < min_boundary_reason_len:
        issues.append(
            ReceiptValidationIssue(
                code="BOUNDARY_REASON_TOO_SHORT",
                message=(f"Boundary reason len {len(receipt.boundary_reason)} "
                         f"< minimum {min_boundary_reason_len}."),
                remediation=(f"Supply boundary justification of at least "
                             f"{min_boundary_reason_len} characters."),
            ))
    if require_boundary_evidence and not (
            receipt.has_commit_boundary_test_delta or
            receipt.boundary_evidence_commit_sha == exp_sha):
        issues.append(
            ReceiptValidationIssue(
                code="MISSING_BOUNDARY_EVIDENCE",
                message=("inconclusive_boundary needs a single-commit test "
                         "delta or exact commit-bound verification evidence."),
                remediation="Add unit test delta in parent(C)..C or attach a "
                "RedGreenVerdict bound to this exact commit.",
            ))


@dataclass(frozen=True)
class ReceiptSoundnessValidator:
    """Validates direct `B1`/`B3` and carried-forward `B2` proof receipts."""

    anchor_checker: StateAnchorChecker = field(
        default_factory=StateAnchorChecker)
    min_boundary_reason_len: int = MIN_BOUNDARY_REASON_LEN
    check_origin_reachability: bool = True
    check_b2_dependency_parity: bool = True
    max_hops: int = MAX_DEP_HOPS
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES

    def __post_init__(self) -> None:
        if not isinstance(self.anchor_checker, StateAnchorChecker):
            raise ValueError(
                "Invalid anchor_checker: expected StateAnchorChecker.")
        object.__setattr__(
            self,
            "min_boundary_reason_len",
            require_int(self.min_boundary_reason_len,
                        label="min_boundary_reason_len",
                        minimum=1),
        )
        object.__setattr__(
            self,
            "check_origin_reachability",
            require_bool(self.check_origin_reachability,
                         label="check_origin_reachability"),
        )
        object.__setattr__(
            self,
            "check_b2_dependency_parity",
            require_bool(self.check_b2_dependency_parity,
                         label="check_b2_dependency_parity"),
        )
        object.__setattr__(
            self, "max_hops",
            require_int(self.max_hops, label="max_hops", minimum=0))
        object.__setattr__(
            self,
            "max_package_siblings",
            require_int(self.max_package_siblings,
                        label="max_package_siblings",
                        minimum=1),
        )
        object.__setattr__(
            self,
            "max_blob_bytes",
            require_int(self.max_blob_bytes, label="max_blob_bytes", minimum=1),
        )

    def _validation_policy(self) -> B2ValidationPolicy:
        return B2ValidationPolicy(
            anchor_checker=self.anchor_checker,
            check_origin_reachability=self.check_origin_reachability,
            check_b2_dependency_parity=self.check_b2_dependency_parity,
            max_hops=self.max_hops,
            max_package_siblings=self.max_package_siblings,
            max_blob_bytes=self.max_blob_bytes,
        )

    def validate_authoring_receipt(
        self,
        receipt: AuthoringFileReceipt,
        *,
        commit_provider: CommitFileProvider,
        commit_sha: str,
        diff_span: FileDiffLineSpans | None = None,
        hunks: Sequence[StatefulHunkSpan] | None = None,
        allow_unaudited_scope_deferral: bool = False,
    ) -> ReceiptValidationResult:
        """Validates a cached `B1` `AuthoringFileReceipt` against `commit_sha`."""
        clean_sha = normalize_git_oid(commit_sha, label="commit_sha")
        issues, anchor_res = check_authoring_provenance_live(
            receipt,
            commit_provider=commit_provider,
            commit_sha=clean_sha,
            policy=self._validation_policy(),
            diff_span=diff_span,
            hunks=hunks,
            allow_unaudited_scope_deferral=allow_unaudited_scope_deferral,
        )
        needs_audit = receipt.requires_stage2_scope_audit
        ok = not issues
        enf_ok = ok and not (needs_audit and
                             not receipt.stage2_scope_audit_verified)
        return ReceiptValidationResult(
            valid=ok,
            verified_mode=receipt.disposition.proof_mode,
            enforce_allowed=enf_ok,
            issues=tuple(issues),
            anchor_result=anchor_res,
            requires_stage2_scope_audit=needs_audit,
        )

    def _check_embedded_authoring_provenance(
        self,
        receipt: FormalProofReceipt,
        commit_provider: CommitFileProvider,
        exp_sha: str,
        issues: list[ReceiptValidationIssue],
    ) -> frozenset[str]:
        verified: set[str] = set()
        for fp, prov in sorted(receipt.authoring_provenance.items()):
            try:
                live = compute_authoring_file_provenance(
                    commit_provider,
                    exp_sha,
                    fp,
                    engine=prov.engine,
                    old_path=prov.old_path,
                    is_constant_state_reset=prov.is_constant_state_reset,
                    has_domain_restriction=prov.has_domain_restriction,
                    max_hops=self.max_hops,
                    max_package_siblings=self.max_package_siblings,
                    max_blob_bytes=self.max_blob_bytes,
                )
            except FormalGateError as exc:
                issues.append(
                    ReceiptValidationIssue(
                        code="PROVENANCE_UNAVAILABLE",
                        file_path=fp,
                        message=exc.message,
                        remediation="Ensure commit objects exist locally.",
                    ))
                continue
            if live != prov:
                issues.append(
                    ReceiptValidationIssue(
                        code="AUTHORING_PROVENANCE_DRIFT",
                        file_path=fp,
                        message=(f"Authoring provenance for {fp!r} drifted "
                                 f"from commit {exp_sha[:12]}."),
                        remediation="Re-run authoring proof for this file.",
                    ))
            elif prov.engine != "none":
                verified.add(fp)
        return frozenset(verified)

    def validate_receipt(
        self,
        receipt: FormalProofReceipt,
        *,
        expected_commit_sha: str,
        expected_parent_sha: str | None | Literal[UnsetType.TOKEN] = UNSET,
        state_gate_mode: StateGateMode = "ENFORCE",
        required_stateful_files: Iterable[str] | None = None,
        hunks_by_file: Mapping[str, Sequence[StatefulHunkSpan]] | None = None,
        diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
        commit_provider: CommitFileProvider | None = None,
        origin_receipt: FormalProofReceipt | None = None,
        origin_diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
        verify_authoring_provenance: bool = False,
        require_boundary_evidence_under_enforce: bool = True,
    ) -> ReceiptValidationResult:
        """Validates exact SHA, mode, anchors, scope audit, and `B2` chain."""
        exp_sha = normalize_git_oid(expected_commit_sha,
                                    label="expected_commit_sha")
        gate_mode = normalize_state_gate_mode(state_gate_mode,
                                              label="state_gate_mode")
        issues: list[ReceiptValidationIssue] = []
        digest = compute_receipt_sha256(receipt)
        _check_policy_header_fields(
            receipt,
            exp_sha=exp_sha,
            expected_parent_sha=expected_parent_sha,
            min_boundary_reason_len=self.min_boundary_reason_len,
            require_boundary_evidence=require_boundary_evidence_under_enforce,
            issues=issues,
        )
        req_files = (tuple(
            sorted({
                normalize_relative_path(raw, label="required_stateful_files")
                for raw in required_stateful_files
            })) if required_stateful_files is not None else ())
        hunk_files = (tuple(
            sorted({
                normalize_relative_path(raw, label="hunks_by_file")
                for raw in hunks_by_file
            })) if hunks_by_file is not None else ())
        expected_files = tuple(sorted(set(req_files) | set(hunk_files)))
        if receipt.verified_mode == "stateless_fast_skip" and expected_files:
            issues.append(
                ReceiptValidationIssue(
                    code="FAST_SKIP_WITH_STATEFUL_FILES",
                    message=(f"stateless_fast_skip cannot cover stateful "
                             f"file(s): {list(expected_files)}."),
                    remediation="Run formal verification on stateful files.",
                ))
        verified_auth_files: frozenset[str] = frozenset()
        if verify_authoring_provenance:
            if commit_provider is None:
                issues.append(
                    ReceiptValidationIssue(
                        code="PROVENANCE_UNAVAILABLE",
                        message=("verify_authoring_provenance=True requires "
                                 "a non-None commit_provider."),
                        remediation="Supply a CommitFileProvider to verify "
                        "authoring provenance.",
                    ))
            else:
                verified_auth_files = self._check_embedded_authoring_provenance(
                    receipt, commit_provider, exp_sha, issues)
        anchor_res: AnchorCheckResult | None = None
        if receipt.verified_mode == "advisory_unverified":
            check_anchors = len(receipt.coverage_map) > 0
            anchor_req: tuple[str, ...] | None = None
            anchor_hunks = None
        else:
            check_anchors = (receipt.verified_mode != "stateless_fast_skip" and
                             (len(receipt.coverage_map) > 0 or
                              bool(expected_files)))
            anchor_req = req_files or None
            anchor_hunks = hunks_by_file
        has_anchors = any(
            bool(d.anchors) for d in receipt.coverage_map.dispositions.values())
        needs_provider = (
            receipt.b2_carry_forward is not None or
            (check_anchors and has_anchors))
        if commit_provider is None and needs_provider:
            issues.append(
                ReceiptValidationIssue(
                    code="COMMIT_PROVIDER_REQUIRED",
                    message=(
                        "Live CommitFileProvider is required under ENFORCE to "
                        "verify anchored symbol spans and B2 provenance."),
                    remediation="Supply a non-None CommitFileProvider when "
                    "validating anchored or B2 receipts.",
                ))
        if check_anchors:
            try:
                anchor_res = self.anchor_checker.check_coverage_map(
                    receipt.coverage_map,
                    required_files=anchor_req,
                    hunks_by_file=anchor_hunks,
                    diffs_by_file=diffs_by_file,
                    commit_provider=commit_provider,
                    commit_sha=exp_sha if commit_provider is not None else None,
                )
            except (CommitFileProviderError, FormalGateError) as exc:
                issues.append(
                    ReceiptValidationIssue(
                        code="ANCHOR_PROVIDER_ERROR",
                        message=str(exc),
                        remediation="Verify commit objects are readable.",
                    ))
            if anchor_res is not None and not anchor_res.passed:
                issues.extend(anchor_violations_to_issues(anchor_res))
        b2_decision: B2CarryForwardDecision | None = None
        if receipt.b2_carry_forward is not None:
            if origin_receipt is None:
                issues.append(
                    ReceiptValidationIssue(
                        code="B2_ORIGIN_RECEIPT_REQUIRED",
                        message=(
                            "B2 carried-forward receipt requires its direct "
                            "origin_receipt under ENFORCE."),
                        remediation="Pass or cache the direct origin receipt "
                        "for origin_commit_sha before ENFORCE validation.",
                    ))
            b2_decision, b2_issues = validate_b2_provenance(
                receipt,
                receipt.b2_carry_forward,
                expected_sha=exp_sha,
                policy=self._validation_policy(),
                commit_provider=commit_provider,
                origin_receipt=origin_receipt,
                origin_diffs_by_file=origin_diffs_by_file,
                verified_authoring_files=verified_auth_files,
            )
            issues.extend(b2_issues)
        enforce_ok = not issues
        valid = (
            enforce_ok if gate_mode == "ENFORCE" else
            not [i for i in issues if i.code not in ENFORCE_ONLY_ISSUE_CODES])
        return ReceiptValidationResult(
            valid=valid,
            verified_mode=receipt.verified_mode,
            enforce_allowed=enforce_ok,
            issues=tuple(issues),
            anchor_result=anchor_res,
            b2_decision=b2_decision,
            requires_stage2_scope_audit=receipt.requires_stage2_scope_audit,
            receipt_sha256=digest,
        )


__all__ = [
    "ENFORCE_ONLY_ISSUE_CODES",
    "ReceiptSoundnessValidator",
]
