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
"""Helper checks for `B1` authoring provenance and `B2` carry-forward chains."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
)
from lib.dependency_graph import MAX_DEP_HOPS, MAX_PACKAGE_SIBLINGS
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import FormalGateError
from lib.formal.anchor_types import StatefulHunkSpan
from lib.formal.coverage_map_types import AnchorCheckResult
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.receipt_b1_b2 import compute_authoring_file_provenance
from lib.formal.receipt_b2_exemptions import (
    check_origin_per_file_dispositions,)
from lib.formal.receipt_codec import compute_receipt_sha256
from lib.formal.receipt_provenance_types import (
    B2CarryForwardDecision,
    CarriedForwardReceiptProvenance,
)
from lib.formal.receipt_result_types import ReceiptValidationIssue
from lib.formal.receipt_types import AuthoringFileReceipt, FormalProofReceipt

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)
_REVERIFY_ORIGIN: Final[str] = "Re-verify origin commit directly."
_REVERIFY_CAND: Final[str] = "Re-run direct verification on candidate SHA."


@dataclass(frozen=True)
class B2ValidationPolicy:
    """Bounded-traversal and reachability options for live validation."""

    anchor_checker: StateAnchorChecker = field(
        default_factory=StateAnchorChecker)
    check_origin_reachability: bool = True
    check_b2_dependency_parity: bool = True
    max_hops: int = MAX_DEP_HOPS
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES


def is_commit_reachable(commit_provider: CommitFileProvider,
                        commit_sha: str) -> bool:
    """Returns True if `commit_sha` resolves to a local commit/tree."""
    obj_exists = getattr(commit_provider, "object_exists", None)
    if callable(obj_exists):
        return bool(obj_exists(f"{commit_sha}^{{commit}}"))
    try:
        commit_provider.build_tree_snapshot_view(commit_sha)
        return True
    except CommitFileProviderError:
        return False


def _issue(code: str,
           msg: str,
           fix: str,
           fp: str = "",
           det: Mapping[str, Any] | None = None) -> ReceiptValidationIssue:
    return ReceiptValidationIssue(code=code,
                                  message=msg,
                                  remediation=fix,
                                  file_path=fp,
                                  details=det or {})


def _add(issues: list[ReceiptValidationIssue],
         code: str,
         msg: str,
         fix: str,
         fp: str = "",
         det: Mapping[str, Any] | None = None) -> None:
    issues.append(_issue(code, msg, fix, fp, det))


def _dep_drift_issue(kind: str, paths: list[str]) -> ReceiptValidationIssue:
    det = {"drift_kind": kind, "conflicting_paths": paths}
    label = kind.replace("_", " ")
    return _issue("B2_DEPENDENCY_DRIFT", f"Dependency {label} drifted: {paths}.",
                  "Invalidate B2 carry-forward and re-verify.", "", det)


def _disallow_b2(base: Any, rec: FormalProofReceipt,
                 dec: B2CarryForwardDecision, reason: str,
                 paths: tuple[str, ...]) -> B2CarryForwardDecision:
    return B2CarryForwardDecision(allowed=False,
                                  invalidation_reason=reason,
                                  conflicting_dependency_paths=paths,
                                  origin_parent_sha=base.origin_parent_sha,
                                  candidate_parent_sha=rec.parent_sha,
                                  hop_count=dec.hop_count)


def anchor_violations_to_issues(
    anchor_result: AnchorCheckResult,
    *,
    code_prefix: str = "ANCHOR_",
) -> list[ReceiptValidationIssue]:
    """Translates `AnchorViolation` records into `ReceiptValidationIssue`s."""
    return [
        _issue(f"{code_prefix}{v.code}", v.message, v.remediation, v.file_path,
               dict(v.details)) for v in anchor_result.violations
    ]


def check_authoring_provenance_live(
    receipt: AuthoringFileReceipt,
    *,
    commit_provider: CommitFileProvider,
    commit_sha: str,
    policy: B2ValidationPolicy,
    diff_span: FileDiffLineSpans | None = None,
    hunks: Sequence[StatefulHunkSpan] | None = None,
    allow_unaudited_scope_deferral: bool = False,
) -> tuple[tuple[ReceiptValidationIssue, ...], AnchorCheckResult | None]:
    """Validates one `AuthoringFileReceipt` against `commit_provider`."""
    issues: list[ReceiptValidationIssue] = []
    prov = receipt.provenance
    try:
        live = compute_authoring_file_provenance(
            commit_provider,
            commit_sha,
            prov.rel_path,
            engine=prov.engine,
            old_path=prov.old_path,
            is_constant_state_reset=prov.is_constant_state_reset,
            has_domain_restriction=prov.has_domain_restriction,
            max_hops=policy.max_hops,
            max_package_siblings=policy.max_package_siblings,
            max_blob_bytes=policy.max_blob_bytes,
        )
    except FormalGateError as exc:
        fix = exc.remediation or "Verify commit objects are available locally."
        _add(issues, "PROVENANCE_UNAVAILABLE", exc.message, fix, prov.rel_path)
        live = None
    if live is not None:
        short = commit_sha[:12]
        fix_b1 = "Re-run authoring formal verification."
        checks = (
            (live.pre_blob_sha != prov.pre_blob_sha, "PRE_BLOB_SHA_MISMATCH",
             f"pre_blob_sha {prov.pre_blob_sha!r} != {live.pre_blob_sha!r}.",
             fix_b1),
            (live.post_blob_sha_or_deleted != prov.post_blob_sha_or_deleted,
             "POST_BLOB_SHA_MISMATCH", f"post_blob_sha drifted at {short}.",
             fix_b1),
            (live.dependency_tree_digest != prov.dependency_tree_digest,
             "DEPENDENCY_TREE_DIGEST_MISMATCH",
             f"dependency_tree_digest drifted for {prov.rel_path!r}.",
             "Re-verify after dependency updates."),
        )
        issues.extend(
            _issue(code, msg, fix, prov.rel_path)
            for cond, code, msg, fix in checks if cond)
    if (receipt.requires_stage2_scope_audit and
            not receipt.stage2_scope_audit_verified and
            not allow_unaudited_scope_deferral):
        _add(issues, "UNAUDITED_STAGE2_SCOPE_REQUIRED",
             f"Proof for {prov.rel_path!r} needs Stage-2 scope audit.",
             "Route proof through Stage-2 ExemptionVerifier.", prov.rel_path)
    anchor_res: AnchorCheckResult | None = None
    try:
        anchor_res = policy.anchor_checker.check_file_disposition(
            receipt.disposition,
            hunks=hunks,
            diff_span=diff_span,
            commit_provider=commit_provider,
            commit_sha=commit_sha)
        if not anchor_res.passed:
            issues.extend(anchor_violations_to_issues(anchor_res))
    except (CommitFileProviderError, FormalGateError) as exc:
        _add(issues, "ANCHOR_PROVIDER_ERROR", str(exc),
             "Verify commit objects are readable.", prov.rel_path)
    return tuple(issues), anchor_res


def check_b2_origin_eligibility(
    receipt: FormalProofReceipt,
    *,
    allow_carried: bool = False,
) -> list[ReceiptValidationIssue]:
    """Returns eligibility issues preventing `receipt` from anchoring `B2`."""
    prior = receipt.b2_carry_forward
    unaud = list(receipt.unaudited_scope_audit_files)
    checks = (
        (prior is not None and not allow_carried,
         "B2_ORIGIN_RECEIPT_NOT_DIRECT",
         "Supplied origin_receipt is itself carried forward.",
         "Pass the original direct B1/B3 receipt."),
        (receipt.verified_mode == "advisory_unverified",
         "B2_ORIGIN_ADVISORY_UNVERIFIED",
         "origin_receipt has verified_mode='advisory_unverified'.",
         _REVERIFY_ORIGIN),
        (receipt.would_block_under_enforce, "B2_ORIGIN_WOULD_BLOCK",
         "origin_receipt is marked would_block_under_enforce=True.",
         "Resolve blocking findings on origin commit."),
        (receipt.blocking_finding_count > 0, "B2_ORIGIN_BLOCKING_FINDINGS",
         f"origin_receipt has {receipt.blocking_finding_count} blocking "
         "finding(s).", "Address blocking findings on origin commit."),
        (bool(unaud), "B2_ORIGIN_UNAUDITED_SCOPE",
         f"Origin receipt has unaudited Stage-2 scope files: {unaud}.",
         "Complete Stage-2 scope audit on origin commit."),
        (prior is not None and allow_carried and
         not prior.carry_decision.allowed, "B2_ORIGIN_CARRY_DISALLOWED",
         "Prior carried receipt has carry_decision.allowed=False.",
         _REVERIFY_ORIGIN),
    )
    return [_issue(c, m, f) for cond, c, m, f in checks if cond]


def _check_origin_git_parent(provider: CommitFileProvider, baseline: Any,
                             issues: list[ReceiptValidationIssue]) -> None:
    """Verifies `baseline.origin_parent_sha` matches origin's true Git parent."""
    get_parents = getattr(provider, "get_commit_parents", None)
    if not callable(get_parents) or not is_commit_reachable(
            provider, baseline.origin_commit_sha):
        return
    try:
        info = get_parents(baseline.origin_commit_sha)
    except CommitFileProviderError as exc:
        _add(issues, "B2_ORIGIN_PARENT_MISMATCH",
             f"Unable to verify origin Git parent: {exc}", _REVERIFY_ORIGIN)
        return
    if (len(info.parents) > 1 or len(info.raw_parent_headers) > 1 or
            info.is_shallow_graft):
        _add(issues, "B2_ORIGIN_PARENT_MISMATCH",
             "Origin commit is a merge or shallow graft.",
             "Linearize/unshallow origin commit and re-verify.")
        return
    actual = str(info.parents[0]).lower() if info.parents else None
    if actual != baseline.origin_parent_sha:
        _add(issues, "B2_ORIGIN_PARENT_MISMATCH",
             f"Origin {baseline.origin_commit_sha[:12]} Git parent "
             f"{actual!r} != baseline {baseline.origin_parent_sha!r}.",
             "Establish a fresh immutable origin baseline.")


def _check_origin_receipt_match(
    receipt: FormalProofReceipt,
    b2: CarriedForwardReceiptProvenance,
    origin_receipt: FormalProofReceipt,
    *,
    anchor_checker: StateAnchorChecker,
    commit_provider: CommitFileProvider | None,
    origin_diffs_by_file: Mapping[str, FileDiffLineSpans] | None,
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
) -> list[ReceiptValidationIssue]:
    issues = check_b2_origin_eligibility(origin_receipt, allow_carried=False)
    base = b2.origin_baseline
    orig_m, rec_m = origin_receipt.verified_mode, receipt.verified_mode
    checks = (
        (rec_m not in (orig_m, "advisory_unverified"),
         "B2_ORIGIN_MODE_MISMATCH",
         f"Carried mode {rec_m!r} != origin mode {orig_m!r}.", _REVERIFY_CAND),
        (frozenset(origin_receipt.coverage_map.files) !=
         base.origin_stateful_files, "B2_ORIGIN_FILES_MISMATCH",
         "origin_receipt coverage_map != baseline.origin_stateful_files.",
         _REVERIFY_ORIGIN),
        (origin_receipt.commit_sha != base.origin_commit_sha,
         "B2_ORIGIN_COMMIT_MISMATCH",
         f"origin_receipt {origin_receipt.commit_sha[:12]} != "
         f"baseline {base.origin_commit_sha[:12]}.",
         "Supply receipt for the exact origin SHA."),
        (origin_receipt.parent_sha != base.origin_parent_sha,
         "B2_ORIGIN_PARENT_MISMATCH",
         "origin_receipt parent_sha disagrees with baseline.",
         "Establish a fresh immutable origin baseline."),
    )
    issues.extend(_issue(c, m, f) for cond, c, m, f in checks if cond)
    actual_hash = compute_receipt_sha256(origin_receipt)
    if actual_hash != b2.origin_receipt_sha256:
        _add(issues, "B2_ORIGIN_RECEIPT_HASH_MISMATCH",
             f"origin_receipt SHA-256 {actual_hash[:12]} != "
             f"recorded {b2.origin_receipt_sha256[:12]}.", _REVERIFY_ORIGIN)
    for code, msg, fix, fp in check_origin_per_file_dispositions(
            receipt, origin_receipt, commit_provider=commit_provider,
            max_blob_bytes=max_blob_bytes):
        issues.append(_issue(code, msg, fix, fp))
    if origin_diffs_by_file is None or commit_provider is None:
        return issues
    try:
        orig_anchor = anchor_checker.check_coverage_map(
            origin_receipt.coverage_map,
            required_files=base.origin_stateful_files,
            diffs_by_file=origin_diffs_by_file,
            commit_provider=commit_provider,
            commit_sha=base.origin_commit_sha)
        if not orig_anchor.passed:
            issues.extend(
                anchor_violations_to_issues(orig_anchor,
                                            code_prefix="B2_ORIGIN_ANCHOR_"))
    except (CommitFileProviderError, FormalGateError) as exc:
        _add(issues, "B2_ORIGIN_ANCHOR_ERROR", str(exc),
             "Verify origin commit objects locally.")
    return issues


def _check_dependency_parity(
    receipt: FormalProofReceipt,
    b2: CarriedForwardReceiptProvenance,
    *,
    expected_sha: str,
    policy: B2ValidationPolicy,
    commit_provider: CommitFileProvider,
    decision: B2CarryForwardDecision,
) -> tuple[B2CarryForwardDecision, list[ReceiptValidationIssue]]:
    """Checks dependency closure and blob parity against live Git objects."""
    issues: list[ReceiptValidationIssue] = []
    base = b2.origin_baseline
    origin_reachable = is_commit_reachable(commit_provider,
                                           base.origin_commit_sha)
    if not origin_reachable and not policy.check_origin_reachability:
        _add(issues, "B2_DEPENDENCY_CHECK_ERROR",
             f"Origin {base.origin_commit_sha[:12]} unreachable for deps.",
             "Fetch/unshallow origin commit or re-verify.")
    # `base.origin_stateful_deps` is unauthenticated cache/history data, so the
    # closure is recomputed at the origin commit as well as at the candidate.
    closure_commits = [("closure", expected_sha)]
    if origin_reachable:
        closure_commits.append(("origin_closure", base.origin_commit_sha))
    for kind, sha in closure_commits:
        try:
            live_deps = commit_provider.stateful_dependency_paths(
                sha, base.origin_stateful_files, max_hops=policy.max_hops,
                max_package_siblings=policy.max_package_siblings,
                include_cap_marker=True, max_blob_bytes=policy.max_blob_bytes)
        except CommitFileProviderError as exc:
            _add(issues, "B2_DEPENDENCY_CHECK_ERROR",
                 f"Dependency closure check failed: {exc}",
                 "Verify origin and candidate commits are readable.")
            return decision, issues
        if live_deps != base.origin_stateful_deps:
            delta = tuple(sorted(live_deps ^ base.origin_stateful_deps))
            issues.append(_dep_drift_issue(kind, list(delta)))
            why = "Stateful dependency path set diverged."
            return _disallow_b2(base, receipt, decision, why, delta), issues
    deps = sorted((base.origin_stateful_deps - {DEP_CAP_EXCEEDED}) -
                  base.origin_stateful_files)
    if not deps or not origin_reachable:
        return decision, issues
    try:
        orig_snap = commit_provider.build_tree_snapshot_view(
            base.origin_commit_sha, max_blob_bytes=policy.max_blob_bytes)
        cand_snap = commit_provider.build_tree_snapshot_view(
            expected_sha, max_blob_bytes=policy.max_blob_bytes)
    except CommitFileProviderError as exc:
        _add(issues, "B2_DEPENDENCY_CHECK_ERROR",
             f"Dependency blob parity check failed: {exc}",
             "Verify origin and candidate commits are readable.")
        return decision, issues
    missing: list[str] = []
    changed: list[str] = []
    for p in deps:
        o_oid, c_oid = orig_snap.blob_oids.get(p), cand_snap.blob_oids.get(p)
        if o_oid is None or c_oid is None:
            missing.append(p)
        elif o_oid != c_oid:
            changed.append(p)
    if missing:
        _add(issues, "B2_DEPENDENCY_CHECK_ERROR",
             f"Missing/unreadable dependency OIDs: {missing}.",
             "Ensure dependency blobs are readable/within cap.", "",
             {"missing_oid_paths": missing})
    if changed:
        issues.append(_dep_drift_issue("content", changed))
    if not missing and not changed:
        return decision, issues
    bad = tuple(sorted(set(missing) | set(changed)))
    why = ("Stateful dependency blob content diverged."
           if changed else "Dependency blob OID missing or unreadable.")
    return _disallow_b2(base, receipt, decision, why, bad), issues


def validate_b2_provenance(
    receipt: FormalProofReceipt,
    b2: CarriedForwardReceiptProvenance,
    *,
    expected_sha: str,
    policy: B2ValidationPolicy,
    commit_provider: CommitFileProvider | None = None,
    origin_receipt: FormalProofReceipt | None = None,
    origin_diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
    verified_authoring_files: Iterable[str] = (),
) -> tuple[B2CarryForwardDecision, tuple[ReceiptValidationIssue, ...]]:
    """Validates `CarriedForwardReceiptProvenance` against live Git objects."""
    issues: list[ReceiptValidationIssue] = []
    decision, base = b2.carry_decision, b2.origin_baseline
    if not decision.allowed:
        _add(issues, "B2_CARRY_FORWARD_DISALLOWED",
             f"Carry-forward rejected: {decision.invalidation_reason}",
             _REVERIFY_CAND)
    if base.has_dep_cap_exceeded:
        _add(issues, "B2_DEP_CAP_EXCEEDED",
             f"Origin baseline includes {DEP_CAP_EXCEEDED!r}.", _REVERIFY_CAND)
    cov_files = set(receipt.coverage_map.files)
    for fp in sorted(base.origin_stateful_files - cov_files):
        _add(issues, "B2_MISSING_ORIGIN_STATEFUL_FILE",
             f"Origin stateful file {fp!r} missing in coverage_map.",
             "Include remapped disposition for all origin files.", fp)
    extra = sorted((cov_files - base.origin_stateful_files) -
                   frozenset(verified_authoring_files))
    for fp in extra:
        _add(issues, "B2_UNATTESTED_EXTRA_FILE",
             f"File {fp!r} in B2 coverage_map lacks verified provenance.",
             "Re-run direct verification or attach authoring provenance.", fp)
    if commit_provider is not None and policy.check_origin_reachability:
        if not is_commit_reachable(commit_provider, base.origin_commit_sha):
            _add(issues, "B2_ORIGIN_COMMIT_UNREACHABLE",
                 f"Origin {base.origin_commit_sha[:12]} unreachable.",
                 "Fetch/unshallow origin commit or re-verify.")
        if (base.origin_parent_sha is not None and not is_commit_reachable(
                commit_provider, base.origin_parent_sha)):
            _add(issues, "B2_ORIGIN_PARENT_UNREACHABLE",
                 f"Origin parent {base.origin_parent_sha[:12]} "
                 "unreachable.", "Fetch/unshallow origin parent commit.")
    if commit_provider is not None:
        _check_origin_git_parent(commit_provider, base, issues)
    if (commit_provider is not None and policy.check_b2_dependency_parity and
            base.origin_stateful_files):
        decision, dep_issues = _check_dependency_parity(
            receipt,
            b2,
            expected_sha=expected_sha,
            policy=policy,
            commit_provider=commit_provider,
            decision=decision)
        issues.extend(dep_issues)
    if origin_receipt is not None:
        issues.extend(
            _check_origin_receipt_match(
                receipt,
                b2,
                origin_receipt,
                anchor_checker=policy.anchor_checker,
                commit_provider=commit_provider,
                origin_diffs_by_file=origin_diffs_by_file,
                max_blob_bytes=policy.max_blob_bytes))
    return decision, tuple(issues)


__all__ = [
    "B2ValidationPolicy",
    "anchor_violations_to_issues",
    "check_authoring_provenance_live",
    "check_b2_origin_eligibility",
    "is_commit_reachable",
    "validate_b2_provenance",
]
