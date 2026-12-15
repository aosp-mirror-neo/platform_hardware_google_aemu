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
"""Pure zero-I/O Partition (i) & (ii) evaluators for `B2InterdiffGate`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from core.errors import FormalGateError
from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    TreeDiffEntry,
)
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal.diff_token_normalizer import LanguageTokenNormalizer
from lib.formal.receipt_schema import (
    FormalProofReceipt,
    ImmutableOriginBaseline,
)
from lib.formal.state_surface import analyze_state_surface
from lib.formal.upload_gate_b2_rebase import B2EvalState
from lib.formal.upload_gate_blobs import (
    BlobComparisonResult,
    compare_commit_blobs_for_fast_skip,
    has_mode_mismatch,
)
from lib.formal.upload_gate_chain import get_blob_oid_at
from lib.formal.upload_gate_diff import synthesize_unified_diff
from lib.formal.upload_gate_results import (
    B2FileEvaluation,
    B2InterdiffEvaluation,
)
from lib.formal.upload_gate_types import (
    AlphaRenameVerdict,
    AlphaRenameVerifier,
    UploadGatePolicy,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class B2CandidatePartitions:
    """Explicit immutable partition sets computed for a candidate commit."""

    origin_surface: frozenset[str]
    cand_changed: frozenset[str]
    unchecked: frozenset[str]


def build_candidate_partitions(
    baseline: ImmutableOriginBaseline,
    entries: Sequence[TreeDiffEntry],
    origin_old: frozenset[str],
) -> B2CandidatePartitions:
    """Computes origin surface, candidate changed paths, and unchecked set."""
    origin_surface = (
        (baseline.origin_stateful_files | baseline.origin_stateful_deps) -
        {DEP_CAP_EXCEEDED})
    changed_paths = {e.path for e in entries if e.path}
    for entry in entries:
        # Track unattested `-M` rename `old_path` in `cand_changed` so moving
        # a stateful source file to a non-code extension (e.g. `.py` -> `.md`)
        # cannot evade Partition (ii) screening under its new non-code path.
        if (entry.status == "R" and entry.old_path and
                entry.old_path not in origin_old):
            changed_paths.add(entry.old_path)
    cand_changed = frozenset(changed_paths)
    # Subtract only `origin_stateful_files` (never `origin_stateful_deps`) so
    # any dependency file modified in candidate_parent..candidate is screened
    # by `analyze_state_surface` (fast-skipping comment edits, blocking state).
    unchecked = frozenset(cand_changed - baseline.origin_stateful_files)
    return B2CandidatePartitions(
        origin_surface=origin_surface,
        cand_changed=cand_changed,
        unchecked=unchecked,
    )


def _is_rename_entry(entry: TreeDiffEntry) -> bool:
    return (entry.status == "R" or
            (entry.old_path is not None and entry.new_path is not None and
             entry.old_path != entry.new_path))


def check_origin_metadata_and_renames(
    state: B2EvalState,
    origin_receipt: FormalProofReceipt,
    baseline: ImmutableOriginBaseline,
    entries: Sequence[TreeDiffEntry],
    *,
    origin_surface: frozenset[str],
) -> B2InterdiffEvaluation | None:
    """Checks origin-file presence, deletion/rename parity, and `-M` targets."""
    cand_by_path = {e.path: e for e in entries if e.path}

    for fp in sorted(baseline.origin_stateful_files):
        entry = cand_by_path.get(fp)
        if entry is None:
            msg = (f"Origin stateful file {fp!r} missing from candidate "
                   f"diff {state.candidate_commit_sha[:12]} "
                   "(single-file revert).")
            state.evals.append(
                B2FileEvaluation(file_path=fp,
                                 partition="origin_surface",
                                 status="rejected",
                                 detail=msg))
            return state.reject("B2_ORIGIN_STATEFUL_FILE_REVERTED", msg, (fp,))
        disp = origin_receipt.coverage_map.get(fp)
        if disp is None:
            continue
        if disp.is_file_deletion != (entry.status == "D"):
            return state.reject("B2_ORIGIN_METADATA_DRIFT",
                                f"Deletion status changed for {fp!r}.", (fp,))
        conflicts = [p for p in (fp, entry.old_path) if p]
        if disp.old_path is not None and entry.old_path != disp.old_path:
            return state.reject(
                "B2_ORIGIN_METADATA_DRIFT",
                f"Rename old_path changed for {fp!r}: "
                f"{disp.old_path!r} -> {entry.old_path!r}.",
                conflicts,
            )
        if disp.old_path is None and _is_rename_entry(entry):
            return state.reject(
                "B2_ORIGIN_METADATA_DRIFT",
                f"Unattested rename into origin file {fp!r} from "
                f"{entry.old_path!r}.",
                conflicts,
            )

    # Reject candidate `-M` renames collapsing an unattested deletion into
    # any origin_surface path (including origin dependencies).
    for entry in entries:
        if (not _is_rename_entry(entry) or not entry.old_path or
                entry.path not in origin_surface):
            continue
        disp = origin_receipt.coverage_map.get(entry.path)
        if disp is None or disp.old_path != entry.old_path:
            return state.reject(
                "B2_ORIGIN_METADATA_DRIFT",
                f"Candidate rename {entry.old_path!r} -> "
                f"{entry.path!r} targets origin surface with "
                "unattested old_path.",
                (entry.path, entry.old_path),
            )
    return None


def _try_stage2_alpha_rename(
    state: B2EvalState,
    fp: str,
    cmp: BlobComparisonResult,
    *,
    o_oid: str | None,
    c_oid: str | None,
    alpha_rename_verifier: AlphaRenameVerifier,
) -> B2InterdiffEvaluation | None:
    stage2 = alpha_rename_verifier(
        rel_path=fp,
        origin_text=cmp.origin_text or "",
        candidate_text=cmp.candidate_text or "",
        origin_commit_sha=state.origin_commit_sha,
        candidate_commit_sha=state.candidate_commit_sha,
        fallback_reason=cmp.fallback_reason,
    )
    if not isinstance(stage2, AlphaRenameVerdict):
        raise TypeError("alpha_rename_verifier must return AlphaRenameVerdict.")
    if stage2.equivalent:
        pairs = stage2.aligned_line_pairs
        if pairs:
            state.post_pairs[fp] = pairs
        state.evals.append(
            B2FileEvaluation(
                file_path=fp,
                partition="origin_surface",
                status="alpha_rename_verified",
                detail=stage2.reason or "Stage-2 alpha-equivalent.",
                origin_blob_oid=o_oid,
                candidate_blob_oid=c_oid,
                aligned_line_pairs_count=len(pairs),
            ))
        return None
    state.evals.append(
        B2FileEvaluation(
            file_path=fp,
            partition="origin_surface",
            status="rejected",
            detail=stage2.reason,
            origin_blob_oid=o_oid,
            candidate_blob_oid=c_oid,
            fallback_reason=cmp.fallback_reason,
        ))
    return state.reject("B2_STAGE2_ALPHA_RENAME_REJECTED", stage2.reason, (fp,))


def _evaluate_origin_surface_file(
    state: B2EvalState,
    origin_receipt: FormalProofReceipt,
    fp: str,
    *,
    inter: TreeDiffEntry | None,
    is_origin_stateful_file: bool,
    commit_provider: CommitFileProvider,
    policy: UploadGatePolicy,
    normalizer: LanguageTokenNormalizer | None,
    alpha_rename_verifier: AlphaRenameVerifier | None,
) -> B2InterdiffEvaluation | None:
    """Evaluates one Partition (i) path; returns a rejection or `None`."""
    old_mode = inter.old_mode if inter is not None else ""
    new_mode = inter.new_mode if inter is not None else ""
    m_err = has_mode_mismatch(old_mode, new_mode)
    if m_err is not None:
        state.evals.append(
            B2FileEvaluation(
                file_path=fp,
                partition="origin_surface",
                status="rejected",
                detail=m_err,
            ))
        return state.reject("B2_MODE_CHANGED", f"{fp}: {m_err}", (fp,))
    try:
        o_oid = get_blob_oid_at(commit_provider, state.origin_commit_sha, fp)
        c_oid = get_blob_oid_at(commit_provider, state.candidate_commit_sha,
                                fp)
    except CommitFileProviderError as exc:
        msg = f"Blob lookup failed for {fp!r}: {exc.message}"
        return state.reject("B2_BLOB_OID_ERROR", msg, (fp,))
    if o_oid is None and c_oid is None:
        disp = origin_receipt.coverage_map.get(fp)
        if disp is None or not disp.is_file_deletion:
            msg = f"Expected blob {fp!r} missing from origin and candidate."
            return state.reject("B2_MISSING_BLOB", msg, (fp,))
        state.evals.append(
            B2FileEvaluation(
                file_path=fp,
                partition="origin_surface",
                status="deleted_equivalent",
                detail="Both origin and candidate delete file.",
            ))
        return None
    if (o_oid is None) != (c_oid is None):
        msg = (f"Blob presence mismatch for {fp!r} between origin and "
               "candidate.")
        return state.reject("B2_BLOB_PRESENCE_MISMATCH", msg, (fp,))
    cmp = compare_commit_blobs_for_fast_skip(
        commit_provider,
        state.origin_commit_sha,
        state.candidate_commit_sha,
        fp,
        old_mode=old_mode,
        new_mode=new_mode,
        origin_blob_oid=o_oid,
        candidate_blob_oid=c_oid,
        max_tokenize_bytes=policy.max_tokenize_bytes,
        normalizer=normalizer,
    )
    if cmp.identical_oid:
        state.evals.append(
            B2FileEvaluation(
                file_path=fp,
                partition="origin_surface",
                status="identical_oid",
                origin_blob_oid=o_oid,
                candidate_blob_oid=c_oid,
            ))
        return None
    if cmp.equivalent:
        state.post_pairs[fp] = cmp.aligned_line_pairs
        state.evals.append(
            B2FileEvaluation(
                file_path=fp,
                partition="origin_surface",
                status="normalized_equivalent",
                detail="Non-executable delta verified by normalizer.",
                origin_blob_oid=o_oid,
                candidate_blob_oid=c_oid,
                aligned_line_pairs_count=len(cmp.aligned_line_pairs),
            ))
        return None
    if cmp.error_kind == "read":
        state.evals.append(
            B2FileEvaluation(
                file_path=fp,
                partition="origin_surface",
                status="rejected",
                detail=cmp.detail,
                origin_blob_oid=o_oid,
                candidate_blob_oid=c_oid,
                fallback_reason=cmp.fallback_reason,
            ))
        return state.reject("B2_BLOB_READ_ERROR", cmp.detail, (fp,))
    # Restrict Stage-2 alpha-rename approval to `origin_stateful_files`
    # (whose anchors are remapped and re-checked on cache hits); transitive
    # `origin_stateful_deps` require deterministic OID/token parity so
    # write-through receipts never poison offline Stage 1 cache checks.
    if alpha_rename_verifier is not None and is_origin_stateful_file:
        return _try_stage2_alpha_rename(
            state,
            fp,
            cmp,
            o_oid=o_oid,
            c_oid=c_oid,
            alpha_rename_verifier=alpha_rename_verifier,
        )
    why = (f"Executable delta in origin surface file {fp!r}: "
           f"{cmp.fallback_reason}.")
    state.evals.append(
        B2FileEvaluation(
            file_path=fp,
            partition="origin_surface",
            status="rejected",
            detail=why,
            origin_blob_oid=o_oid,
            candidate_blob_oid=c_oid,
            fallback_reason=cmp.fallback_reason,
        ))
    return state.reject("B2_EXECUTABLE_DIFF_DETECTED", why, (fp,))


def evaluate_origin_surface_partition(
    state: B2EvalState,
    origin_receipt: FormalProofReceipt,
    *,
    origin_surface: frozenset[str],
    origin_stateful_files: frozenset[str],
    commit_provider: CommitFileProvider,
    interdiff_map: Mapping[str, TreeDiffEntry],
    policy: UploadGatePolicy,
    normalizer: LanguageTokenNormalizer | None,
    alpha_rename_verifier: AlphaRenameVerifier | None,
) -> B2InterdiffEvaluation | None:
    """Evaluates Partition (i): `origin_stateful_files | origin_stateful_deps`.

    NEVER bypasses via `git patch-id`; checks blob OID identity and routes any
    changed blob through the 3-engine `diff_token_normalizer` (plus optional
    Stage-2 `alpha_rename_verifier` on `origin_stateful_files` only so
    dependency parity remains deterministically verifiable on cache hits).
    """
    for fp in sorted(origin_surface):
        rejection = _evaluate_origin_surface_file(
            state,
            origin_receipt,
            fp,
            inter=interdiff_map.get(fp),
            is_origin_stateful_file=fp in origin_stateful_files,
            commit_provider=commit_provider,
            policy=policy,
            normalizer=normalizer,
            alpha_rename_verifier=alpha_rename_verifier,
        )
        if rejection is not None:
            return rejection
    return None


def _assert_partition_complete(
    state: B2EvalState,
    screened_old_paths: frozenset[str] = frozenset(),
) -> None:
    """Raises unless every candidate-changed path was screened by a partition."""
    evaluated = {fe.file_path for fe in state.evals}
    uncovered = sorted(state.cand_changed -
                       (state.origin_surface | evaluated | screened_old_paths))
    if uncovered:
        raise FormalGateError(
            f"B2 partition invariant failed; unscreened paths: {uncovered}.",
            error_code="B2_PARTITION_INCOMPLETE",
            remediation="Re-verify commit directly instead of carrying forward.",
        )


def evaluate_unchecked_candidate_partition(
    state: B2EvalState,
    *,
    unchecked: frozenset[str],
    commit_provider: CommitFileProvider,
    entries: Sequence[TreeDiffEntry],
    policy: UploadGatePolicy,
) -> B2InterdiffEvaluation | None:
    """Evaluates Partition (ii): `candidate_changed_files - origin_stateful_files`."""
    if not unchecked:
        _assert_partition_complete(state)
        return None
    diff_text = synthesize_unified_diff(
        commit_provider,
        state.candidate_parent_sha,
        state.candidate_commit_sha,
        entries,
        max_bytes=policy.max_tokenize_bytes,
        only_paths=unchecked,
    )
    verdict = analyze_state_surface(
        diff_text,
        commit_file_provider=commit_provider,
        commit_sha=state.candidate_commit_sha,
        boundary=policy.boundary,
        max_tokenize_bytes=policy.max_tokenize_bytes,
    )
    for fdec in verdict.file_decisions:
        if fdec.requires_formal_receipt:
            state.evals.append(
                B2FileEvaluation(
                    file_path=fdec.rel_path,
                    partition="unchecked_candidate",
                    status="rejected",
                    detail=f"Requires formal receipt: {fdec.disposition}",
                    fallback_reason=fdec.normalization_fallback_reason,
                ))
        else:
            st = ("stateless_fast_skip" if fdec.disposition
                  == "stateless_fast_skip" else "non_state_code")
            state.evals.append(
                B2FileEvaluation(
                    file_path=fdec.rel_path,
                    partition="unchecked_candidate",
                    status=st,
                    detail=fdec.fast_skip_reason or fdec.disposition,
                ))
    if verdict.requires_formal_receipt:
        bad = sorted(verdict.stateful_files)
        why = (f"Candidate introduced stateful delta outside origin surface: "
               f"{bad}.")
        return state.reject("B2_NEW_STATEFUL_FILE_IN_CANDIDATE", why, bad)
    # `analyze_state_surface` screens a rename's `old_path` together with its
    # `new_path` under one decision keyed by the new path.
    _assert_partition_complete(
        state,
        frozenset(fdec.old_path for fdec in verdict.file_decisions
                  if fdec.old_path))
    return None


__all__ = [
    "B2CandidatePartitions",
    "build_candidate_partitions",
    "check_origin_metadata_and_renames",
    "evaluate_origin_surface_partition",
    "evaluate_unchecked_candidate_partition",
]
