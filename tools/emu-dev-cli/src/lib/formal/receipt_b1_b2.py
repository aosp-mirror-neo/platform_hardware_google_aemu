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
"""`CommitFileProvider`-backed `B1` provenance and `B2` remapping helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from types import MappingProxyType
from typing import Final, Literal

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
)
from lib.commit_tree_index import git_blob_oid_bytes
from lib.dependency_graph import MAX_DEP_HOPS, MAX_PACKAGE_SIBLINGS
from lib.formal.anchor_primitives import (
    FormalGateError,
    UNSET,
    UnsetType,
    normalize_path_map,
    normalize_relative_path,
)
from lib.formal.anchor_types import RemappedAnchor, StatefulHunkSpan
from lib.formal.coverage_map_types import (
    FileCoverageDisposition,
    ReceiptCoverageMap,
)
from lib.formal.disposition_remapper import remap_disposition_anchors
from lib.formal.receipt_b2_exemptions import exempted_hunks_carry_over
from lib.formal.receipt_codec import compute_receipt_sha256
from lib.formal.receipt_primitives import (
    DELETED_BLOB_SENTINEL,
    FormalEngine,
    normalize_git_oid,
    normalize_optional_git_oid,
)
from lib.formal.receipt_provenance_types import (
    AuthoringFileProvenance,
    B2CarryForwardDecision,
    CarriedForwardReceiptProvenance,
)
from lib.formal.receipt_types import (
    AuthoringFileReceipt,
    FormalProofReceipt,
    derive_origin_baseline,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)


def _object_format_for_commit(
    commit_provider: CommitFileProvider,
    commit_sha: str,
) -> str:
    fmt = getattr(commit_provider, "object_format", None)
    if fmt in ("sha1", "sha256"):
        return str(fmt)
    return "sha256" if len(commit_sha) == 64 else "sha1"


def compute_authoring_file_provenance(
    commit_provider: CommitFileProvider,
    commit_sha: str,
    rel_path: str,
    *,
    engine: FormalEngine,
    old_path: str | None = None,
    is_constant_state_reset: bool = False,
    has_domain_restriction: bool = False,
    max_hops: int = MAX_DEP_HOPS,
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
) -> AuthoringFileProvenance:
    """Builds canonical `AuthoringFileProvenance` for one file in `commit_sha`."""
    clean_sha = normalize_git_oid(commit_sha, label="commit_sha")
    norm_rel = normalize_relative_path(rel_path, label="rel_path")
    norm_old = (normalize_relative_path(old_path, label="old_path")
                if old_path is not None else None)
    lookup_old = norm_old if norm_old is not None else norm_rel
    try:
        pair = commit_provider.read_file_pair(
            clean_sha,
            old_path=lookup_old,
            new_path=norm_rel,
            max_bytes=max_blob_bytes,
        )
        dep_digest = commit_provider.dependency_tree_digest(
            clean_sha,
            (norm_rel,),
            max_hops=max_hops,
            max_package_siblings=max_package_siblings,
            max_blob_bytes=max_blob_bytes,
        )
    except CommitFileProviderError as exc:
        raise FormalGateError(
            f"Unable to resolve provenance for {norm_rel!r} at "
            f"{clean_sha[:12]}: {exc.message}",
            error_code="PROVENANCE_RESOLUTION_FAILED",
            remediation="Ensure the commit and parent objects exist locally.",
            cause=exc,
        ) from exc

    obj_fmt = _object_format_for_commit(commit_provider, clean_sha)
    pre_oid: str | None = pair.pre_blob_oid
    if pre_oid is None and not pair.is_root_commit and pair.pre_text is not None:
        pre_oid = git_blob_oid_bytes(
            pair.pre_text.encode("utf-8"),
            object_format=obj_fmt,
        )

    post_oid: str | None = pair.post_blob_oid
    if post_oid is None and pair.post_text is not None:
        post_oid = git_blob_oid_bytes(
            pair.post_text.encode("utf-8"),
            object_format=obj_fmt,
        )

    if post_oid is None and pre_oid is None:
        raise FormalGateError(
            f"Path {norm_rel!r} does not exist in commit {clean_sha[:12]} or "
            "its parent.",
            error_code="FILE_ABSENT_IN_COMMIT",
            remediation="Verify the repo-relative path belongs to the commit.",
        )

    post_or_deleted = DELETED_BLOB_SENTINEL if post_oid is None else post_oid
    return AuthoringFileProvenance(
        rel_path=norm_rel,
        pre_blob_sha=pre_oid,
        post_blob_sha_or_deleted=post_or_deleted,
        dependency_tree_digest=dep_digest,
        engine=engine,
        is_constant_state_reset=is_constant_state_reset,
        has_domain_restriction=has_domain_restriction,
        old_path=norm_old if norm_old != norm_rel else None,
    )


def compose_b1_coverage_map(
    authoring_receipts: Sequence[AuthoringFileReceipt],
) -> tuple[ReceiptCoverageMap, Mapping[str, AuthoringFileProvenance], tuple[
        str, ...]]:
    """Composes per-file `B1` authoring receipts into a coverage map.

    Returns `(coverage_map, provenance_by_path, stage2_scope_audit_paths)`
    where `stage2_scope_audit_paths` contains sorted file paths whose
    `AnchoredProof` requires Stage-2 `ExemptionVerifier` scope audit
    (`is_constant_state_reset` or `has_domain_restriction`) and has not yet
    been marked `stage2_scope_audit_verified=True`.
    """
    dispositions: dict[str, FileCoverageDisposition] = {}
    provenances: dict[str, AuthoringFileProvenance] = {}
    audit_needed: list[str] = []
    for item in authoring_receipts:
        if not isinstance(item, AuthoringFileReceipt):
            raise ValueError(
                "Expected AuthoringFileReceipt sequence element, got "
                f"{type(item).__name__}.")
        path = item.provenance.rel_path
        if path in dispositions:
            raise FormalGateError(
                f"Duplicate authoring receipt for stateful file {path!r}.",
                error_code="DUPLICATE_AUTHORING_RECEIPT",
                remediation="Select one canonical authoring receipt per file.",
            )
        dispositions[path] = item.disposition
        provenances[path] = item.provenance
        if (item.requires_stage2_scope_audit and
                not item.stage2_scope_audit_verified):
            audit_needed.append(path)
    return (
        ReceiptCoverageMap(dispositions=dispositions),
        MappingProxyType(provenances),
        tuple(sorted(audit_needed)),
    )


def _read_b2_remap_blobs(
    commit_provider: CommitFileProvider,
    path: str,
    pre_path: str,
    *,
    orig_sha: str,
    cand_sha: str,
    orig_par: str | None,
    cand_par: str | None,
    need_post: bool,
    need_pre: bool,
    max_blob_bytes: int,
) -> tuple[str | None, str | None, str | None, str | None]:
    try:
        op_blob = (commit_provider.read_blob_text(
            orig_sha, path, max_bytes=max_blob_bytes) if need_post else None)
        cp_blob = (commit_provider.read_blob_text(
            cand_sha, path, max_bytes=max_blob_bytes) if need_post else None)
        opr_blob: str | None = None
        cpr_blob: str | None = None
        if need_pre:
            opr_blob = ("" if orig_par is None else
                        commit_provider.read_blob_text(
                            orig_par, pre_path, max_bytes=max_blob_bytes))
            cpr_blob = ("" if cand_par is None else
                        commit_provider.read_blob_text(
                            cand_par, pre_path, max_bytes=max_blob_bytes))
    except CommitFileProviderError as exc:
        raise FormalGateError(
            f"Failed reading blobs while remapping {path!r} for B2: "
            f"{exc.message}",
            error_code="B2_REMAP_READ_ERROR",
            remediation="Verify origin and candidate commits exist locally.",
            cause=exc,
        ) from exc
    return op_blob, cp_blob, opr_blob, cpr_blob


def remap_receipt_coverage_map_for_b2(
    origin_receipt: FormalProofReceipt,
    *,
    commit_provider: CommitFileProvider,
    origin_commit_sha: str,
    candidate_commit_sha: str,
    origin_parent_sha: str | None,
    candidate_parent_sha: str | None,
    candidate_hunks_by_file: Mapping[str, Sequence[StatefulHunkSpan]] |
    None = None,
    aligned_post_pairs_by_file: Mapping[str, Sequence[tuple[int, int]]] |
    None = None,
    aligned_pre_pairs_by_file: Mapping[str, Sequence[tuple[int, int]]] |
    None = None,
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
) -> tuple[ReceiptCoverageMap | None, Mapping[str, tuple[RemappedAnchor, ...]]]:
    """Remaps `origin_receipt`'s `ReceiptCoverageMap` anchors onto `candidate`.

    Handles both same-parent amends (remapping post-image blobs only) and
    upstream rebases (`candidate_parent_sha != origin_parent_sha`, additionally
    remapping pre-image `old_step` / deletion anchors). Returns `(None, outcomes)`
    fail-closed if any anchor fails remapping or an exempted hunk does not carry
    over; a file rejected for its exemptions has no entry in `outcomes`.
    """
    if not isinstance(origin_receipt, FormalProofReceipt):
        raise ValueError(
            f"Expected FormalProofReceipt, got {type(origin_receipt).__name__}."
        )
    orig_sha = normalize_git_oid(origin_commit_sha, label="origin_commit_sha")
    cand_sha = normalize_git_oid(candidate_commit_sha,
                                 label="candidate_commit_sha")
    orig_par = normalize_optional_git_oid(origin_parent_sha,
                                          label="origin_parent_sha")
    cand_par = normalize_optional_git_oid(candidate_parent_sha,
                                          label="candidate_parent_sha")
    if orig_sha != origin_receipt.commit_sha:
        raise ValueError(
            f"origin_commit_sha {orig_sha!r} != origin_receipt.commit_sha "
            f"{origin_receipt.commit_sha!r}.")
    if orig_par != origin_receipt.parent_sha:
        raise ValueError(
            f"origin_parent_sha {orig_par!r} != origin_receipt.parent_sha "
            f"{origin_receipt.parent_sha!r}.")
    hunks_map = (normalize_path_map(candidate_hunks_by_file,
                                    label="candidate_hunks_by_file")
                 if candidate_hunks_by_file is not None else {})
    post_pairs_map = (normalize_path_map(aligned_post_pairs_by_file,
                                         label="aligned_post_pairs_by_file")
                      if aligned_post_pairs_by_file is not None else {})
    pre_pairs_map = (normalize_path_map(aligned_pre_pairs_by_file,
                                        label="aligned_pre_pairs_by_file")
                     if aligned_pre_pairs_by_file is not None else {})

    rebased = orig_par != cand_par
    remapped_disps: dict[str, FileCoverageDisposition] = {}
    outcomes_by_file: dict[str, tuple[RemappedAnchor, ...]] = {}
    all_ok = True

    for path, disp in origin_receipt.coverage_map.dispositions.items():
        cand_hunks = tuple(hunks_map.get(path, disp.stateful_hunks))
        has_ex = bool(disp.exemptions)
        post_pairs = post_pairs_map.get(path)
        pre_pairs = pre_pairs_map.get(path) if rebased else None
        need_post = bool(disp.post_anchors or has_ex)
        need_pre = bool(rebased and (disp.pre_anchors or has_ex))
        op_blob, cp_blob, opr_blob, cpr_blob = _read_b2_remap_blobs(
            commit_provider,
            path,
            disp.old_path or path,
            orig_sha=orig_sha,
            cand_sha=cand_sha,
            orig_par=orig_par,
            cand_par=cand_par,
            need_post=need_post,
            need_pre=need_pre,
            max_blob_bytes=max_blob_bytes,
        )
        if has_ex and not exempted_hunks_carry_over(
                disp, cand_hunks, op_blob, cp_blob, rebased=rebased,
                orig_pre=opr_blob, cand_pre=cpr_blob,
                post_line_pairs=post_pairs, pre_line_pairs=pre_pairs):
            all_ok = False
            continue
        orig_post: str | None | Literal[UnsetType.TOKEN] = (
            op_blob if disp.post_anchors else UNSET)
        cand_post: str | None | Literal[UnsetType.TOKEN] = (
            cp_blob if disp.post_anchors else UNSET)
        orig_pre: str | None | Literal[UnsetType.TOKEN] = (
            opr_blob if (rebased and disp.pre_anchors) else UNSET)
        cand_pre: str | None | Literal[UnsetType.TOKEN] = (
            cpr_blob if (rebased and disp.pre_anchors) else UNSET)

        aligned_pre = (pre_pairs_map.get(path) if
                       (rebased and disp.pre_anchors) else None)
        new_disp, outcomes = remap_disposition_anchors(
            disp,
            origin_post_text=orig_post,
            candidate_post_text=cand_post,
            aligned_post_token_line_pairs=post_pairs_map.get(path),
            origin_pre_text=orig_pre,
            candidate_pre_text=cand_pre,
            aligned_pre_token_line_pairs=aligned_pre,
            candidate_stateful_hunks=cand_hunks,
        )
        outcomes_by_file[path] = outcomes
        if new_disp is None:
            all_ok = False
            continue
        if not disp.post_anchors and not (rebased and disp.pre_anchors):
            new_disp = replace(new_disp, stateful_hunks=cand_hunks)
        remapped_disps[path] = new_disp

    frozen_outcomes = MappingProxyType(outcomes_by_file)
    if not all_ok:
        return None, frozen_outcomes
    return ReceiptCoverageMap(dispositions=remapped_disps), frozen_outcomes


def build_carried_forward_receipt(
    origin_receipt: FormalProofReceipt,
    *,
    candidate_commit_sha: str,
    candidate_parent_sha: str | None,
    remapped_coverage_map: ReceiptCoverageMap,
    origin_stateful_deps: Iterable[str] = (),
    carry_decision: B2CarryForwardDecision | None = None,
    patch_id: str = "",
    recorded_at: str = "",
    formal_scratch_dir: str | None = None,
    has_commit_boundary_test_delta: bool = False,
    boundary_evidence_commit_sha: str | None = None,
    would_block_under_enforce: bool | None = None,
) -> FormalProofReceipt:
    """Builds a `B2` carried-forward receipt preserving `origin_commit_sha`.

    When `origin_receipt` is itself a `B2` receipt (`PS2 -> PS3` hop), its
    immutable `origin_baseline` and `origin_receipt_sha256` are carried forward
    unchanged and `hop_count` increments by 1.
    """
    if origin_receipt.verified_mode == "advisory_unverified":
        raise FormalGateError(
            "Cannot carry forward an 'advisory_unverified' receipt via B2.",
            error_code="B2_ADVISORY_SOURCE_REJECTED",
            remediation="Re-verify the commit directly before carry-forward.",
        )
    cand_sha = normalize_git_oid(candidate_commit_sha,
                                 label="candidate_commit_sha")
    cand_par = normalize_optional_git_oid(candidate_parent_sha,
                                          label="candidate_parent_sha")
    prior_b2 = origin_receipt.b2_carry_forward
    if prior_b2 is not None:
        baseline = prior_b2.origin_baseline
        origin_digest = prior_b2.origin_receipt_sha256
        next_hop = prior_b2.carry_decision.hop_count + 1
    else:
        baseline = derive_origin_baseline(origin_receipt, origin_stateful_deps)
        origin_digest = compute_receipt_sha256(origin_receipt)
        next_hop = 1

    decision = (carry_decision
                if carry_decision is not None else B2CarryForwardDecision(
                    allowed=True,
                    origin_parent_sha=baseline.origin_parent_sha,
                    candidate_parent_sha=cand_par,
                    hop_count=next_hop,
                ))
    if decision.origin_parent_sha != baseline.origin_parent_sha:
        raise ValueError(
            "carry_decision.origin_parent_sha does not match immutable "
            "origin_baseline.origin_parent_sha.")
    if decision.candidate_parent_sha != cand_par:
        raise ValueError("carry_decision.candidate_parent_sha does not match "
                         "candidate_parent_sha.")
    provenance = CarriedForwardReceiptProvenance(
        origin_baseline=baseline,
        origin_receipt_sha256=origin_digest,
        carry_decision=decision,
    )
    mode = (remapped_coverage_map.aggregate_mode()
            if len(remapped_coverage_map) > 0 else origin_receipt.verified_mode)
    if not decision.allowed:
        mode = "advisory_unverified"
    effective_block = (
        (not decision.allowed) or origin_receipt.would_block_under_enforce
        if would_block_under_enforce is None else would_block_under_enforce)
    return FormalProofReceipt(
        commit_sha=cand_sha,
        parent_sha=cand_par,
        verified_mode=mode,
        would_block_under_enforce=effective_block,
        coverage_map=remapped_coverage_map,
        b2_carry_forward=provenance,
        blocking_finding_count=origin_receipt.blocking_finding_count,
        boundary_reason=origin_receipt.boundary_reason,
        boundary_evidence_commit_sha=boundary_evidence_commit_sha,
        has_commit_boundary_test_delta=has_commit_boundary_test_delta,
        verifier_self_modified_files=origin_receipt.
        verifier_self_modified_files,
        stage2_scope_audited_files=origin_receipt.stage2_scope_audited_files,
        patch_id=patch_id,
        change_key=origin_receipt.change_key,
        recorded_at=recorded_at,
        formal_scratch_dir=(origin_receipt.formal_scratch_dir if
                            formal_scratch_dir is None else formal_scratch_dir),
    )


__all__ = [
    "build_carried_forward_receipt",
    "compose_b1_coverage_map",
    "compute_authoring_file_provenance",
    "remap_receipt_coverage_map_for_b2",
]
