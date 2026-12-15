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
"""Pure zero-I/O exact-blob-OID two-tier `B2InterdiffGate`."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    TreeDiffEntry,
)
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal.anchor_primitives import UNSET, UnsetType
from lib.formal.diff_token_normalizer import LanguageTokenNormalizer
from lib.formal.receipt_schema import (
    FormalProofReceipt,
    ImmutableOriginBaseline,
    VerifiedMode,
    derive_origin_baseline,
    normalize_git_oid,
    normalize_optional_git_oid,
)
from lib.formal.upload_gate_b2_partitions import (
    B2CandidatePartitions,
    build_candidate_partitions,
    check_origin_metadata_and_renames,
    evaluate_origin_surface_partition,
    evaluate_unchecked_candidate_partition,
)
from lib.formal.upload_gate_b2_rebase import (
    B2EvalState,
    REVERIFY_HINT,
    check_commit_reachability,
    check_origin_eligibility,
    check_origin_git_parent,
    check_upstream_rebase_equivalence,
    index_mode_entries,
)
from lib.formal.upload_gate_blobs import resolve_stateful_deps
from lib.formal.upload_gate_chain import (
    list_commit_diff_entries,
    resolve_single_parent_oid,
)
from lib.formal.upload_gate_results import (
    B2FileEvaluation,
    B2InterdiffEvaluation,
)
from lib.formal.upload_gate_types import (
    AlphaRenameVerifier,
    UploadGatePolicy,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class B2InterdiffGate:
    """Two-tier `B2` interdiff gate anchored to `ImmutableOriginBaseline`.

    Never uses whitespace-blind `git patch-id --stable` as a carry-forward
    bypass; routes changed blob OIDs inside `origin_stateful_files |
    origin_stateful_deps` through the 3-engine `diff_token_normalizer` (plus
    optional Stage-2 `alpha_rename_verifier` on `origin_stateful_files`), and
    screens all candidate-changed paths outside `origin_stateful_files` via
    `analyze_state_surface`.
    """

    normalizer: LanguageTokenNormalizer | None = None

    def _resolve_baseline(
        self,
        state: B2EvalState,
        origin_receipt: FormalProofReceipt,
        *,
        commit_provider: CommitFileProvider,
        origin_stateful_deps: Iterable[str] | None,
        policy: UploadGatePolicy,
    ) -> tuple[ImmutableOriginBaseline | None, B2InterdiffEvaluation | None]:
        if origin_receipt.b2_carry_forward is not None:
            return origin_receipt.b2_carry_forward.origin_baseline, None
        if origin_stateful_deps is not None:
            return derive_origin_baseline(origin_receipt,
                                          origin_stateful_deps), None
        if not origin_receipt.coverage_map.files:
            return derive_origin_baseline(origin_receipt, ()), None
        try:
            deps = resolve_stateful_deps(
                commit_provider,
                origin_receipt.commit_sha,
                origin_receipt.coverage_map.files,
                policy,
            )
        except CommitFileProviderError as exc:
            return None, state.reject(
                "B2_ORIGIN_DEP_ERROR",
                f"Unable to compute origin deps: {exc.message}",
            )
        return derive_origin_baseline(origin_receipt, deps), None

    def _init_eval_state(
        self,
        origin_receipt: FormalProofReceipt,
        *,
        commit_provider: CommitFileProvider,
        candidate_commit_sha: str,
        candidate_parent_sha: str | None | Literal[UnsetType.TOKEN],
        origin_patch_id: str | None,
        candidate_patch_id: str,
        prior_hop_count: int,
    ) -> B2EvalState:
        cand_sha = normalize_git_oid(candidate_commit_sha,
                                     label="candidate_commit_sha")
        cand_par = (resolve_single_parent_oid(commit_provider, cand_sha)
                    if isinstance(candidate_parent_sha, UnsetType) else
                    normalize_optional_git_oid(candidate_parent_sha,
                                               label="candidate_parent_sha"))
        agg_mode: VerifiedMode = (origin_receipt.coverage_map.aggregate_mode()
                                  if len(origin_receipt.coverage_map) > 0 else
                                  origin_receipt.verified_mode)
        prior_b2 = origin_receipt.b2_carry_forward
        base_hops = (max(prior_hop_count, prior_b2.carry_decision.hop_count)
                     if prior_b2 is not None else max(0, prior_hop_count))
        orig_sha = (prior_b2.origin_baseline.origin_commit_sha
                    if prior_b2 is not None else origin_receipt.commit_sha)
        orig_par = (prior_b2.origin_baseline.origin_parent_sha
                    if prior_b2 is not None else origin_receipt.parent_sha)
        patch_id = (origin_receipt.patch_id
                    if origin_patch_id is None else origin_patch_id)
        if prior_b2 is not None and not patch_id:
            patch_id = prior_b2.origin_baseline.origin_patch_id
        return B2EvalState(
            origin_commit_sha=orig_sha,
            candidate_commit_sha=cand_sha,
            origin_parent_sha=orig_par,
            candidate_parent_sha=cand_par,
            hop_count=base_hops + 1,
            origin_patch_id=patch_id,
            candidate_patch_id=candidate_patch_id,
            origin_aggregate_mode=agg_mode,
        )

    def _check_candidate_deps(
        self,
        state: B2EvalState,
        commit_provider: CommitFileProvider,
        baseline: ImmutableOriginBaseline,
        policy: UploadGatePolicy,
    ) -> B2InterdiffEvaluation | None:
        if not baseline.origin_stateful_files:
            return None
        try:
            cand_deps = resolve_stateful_deps(
                commit_provider,
                state.candidate_commit_sha,
                baseline.origin_stateful_files,
                policy,
            )
        except CommitFileProviderError as exc:
            return state.reject("B2_DEPENDENCY_CHECK_ERROR",
                                f"Dependency resolution failed: {exc.message}")
        if DEP_CAP_EXCEEDED in cand_deps:
            return state.reject("B2_DEP_CAP_EXCEEDED",
                                f"Candidate deps hit {DEP_CAP_EXCEEDED!r}.",
                                (DEP_CAP_EXCEEDED,))
        if cand_deps != baseline.origin_stateful_deps:
            delta = sorted(cand_deps ^ baseline.origin_stateful_deps)
            return state.reject("B2_DEPENDENCY_SET_CHANGED",
                                f"Dependency set drifted: {delta}.", delta)
        return None

    def _prepare_interdiff_map(
        self,
        state: B2EvalState,
        commit_provider: CommitFileProvider,
        baseline: ImmutableOriginBaseline,
        partitions: B2CandidatePartitions,
        entries: Sequence[TreeDiffEntry],
        origin_old: frozenset[str],
        policy: UploadGatePolicy,
    ) -> tuple[dict[str, TreeDiffEntry], B2InterdiffEvaluation | None]:
        if state.candidate_parent_sha != state.origin_parent_sha:
            return self._prepare_rebase_interdiff_map(
                state, commit_provider, baseline, partitions, entries,
                origin_old, policy)
        return self._prepare_same_parent_interdiff_map(
            state, commit_provider, partitions, policy)

    def _prepare_rebase_interdiff_map(
        self,
        state: B2EvalState,
        commit_provider: CommitFileProvider,
        baseline: ImmutableOriginBaseline,
        partitions: B2CandidatePartitions,
        entries: Sequence[TreeDiffEntry],
        origin_old: frozenset[str],
        policy: UploadGatePolicy,
    ) -> tuple[dict[str, TreeDiffEntry], B2InterdiffEvaluation | None]:
        orig_par = state.origin_parent_sha
        cand_par = state.candidate_parent_sha
        if orig_par is None or cand_par is None:
            return {}, state.reject(
                "B2_ROOT_PARENT_MISMATCH",
                "Cannot rebase between root and non-root commit.",
            )
        try:
            cand_all_deps = resolve_stateful_deps(
                commit_provider,
                state.candidate_commit_sha,
                partitions.cand_changed,
                policy,
            )
        except CommitFileProviderError as exc:
            return {}, state.reject(
                "B2_DEPENDENCY_CHECK_ERROR",
                f"Candidate closure failed: {exc.message}",
            )
        if DEP_CAP_EXCEEDED in cand_all_deps:
            return {}, state.reject(
                "B2_DEP_CAP_EXCEEDED",
                "Candidate rebase dep closure hit cap.",
                (DEP_CAP_EXCEEDED,),
            )
        cand_old = frozenset(e.old_path for e in entries if e.old_path)
        state.closure = (baseline.sensitivity_closure(
            partitions.cand_changed, cand_all_deps) | origin_old | cand_old)
        rej = check_upstream_rebase_equivalence(
            state,
            commit_provider,
            orig_par,
            cand_par,
            max_tokenize_bytes=policy.max_tokenize_bytes,
            detect_renames=policy.detect_renames,
            normalizer=self.normalizer,
        )
        if rej is not None:
            return {}, rej
        if not partitions.origin_surface:
            return {}, None
        try:
            # Disable rename pairing on rebase interdiffs because upstream
            # renames inside `closure` were already rejected above and `-M`
            # across unrelated upstream files could distort mode lookups.
            interdiff_map, _ = index_mode_entries(
                commit_provider,
                state.origin_commit_sha,
                state.candidate_commit_sha,
                detect_renames=False,
            )
        except CommitFileProviderError as exc:
            return {}, state.reject("B2_INTERDIFF_ERROR",
                                    f"Rebase interdiff failed: {exc.message}")
        return interdiff_map, None

    def _prepare_same_parent_interdiff_map(
        self,
        state: B2EvalState,
        commit_provider: CommitFileProvider,
        partitions: B2CandidatePartitions,
        policy: UploadGatePolicy,
    ) -> tuple[dict[str, TreeDiffEntry], B2InterdiffEvaluation | None]:
        state.closure = partitions.origin_surface | partitions.cand_changed
        try:
            # Same-parent interdiffs preserve `policy.detect_renames` so moved
            # non-stateful files are classified accurately in reverted entries.
            interdiff_map, inter_entries = index_mode_entries(
                commit_provider,
                state.origin_commit_sha,
                state.candidate_commit_sha,
                detect_renames=policy.detect_renames,
            )
        except CommitFileProviderError as exc:
            return {}, state.reject(
                "B2_INTERDIFF_ERROR",
                f"Same-parent interdiff failed: {exc.message}",
            )
        for item in inter_entries:
            fp = item.path
            if (fp and fp not in partitions.origin_surface and
                    fp not in partitions.cand_changed):
                state.evals.append(
                    B2FileEvaluation(
                        file_path=fp,
                        partition="same_parent_reverted",
                        status="reverted_non_stateful",
                        detail="Non-stateful PS1 edit reverted.",
                        origin_blob_oid=item.old_blob_oid,
                        candidate_blob_oid=item.new_blob_oid,
                    ))
        return interdiff_map, None

    def evaluate(
        self,
        origin_receipt: FormalProofReceipt,
        *,
        commit_provider: CommitFileProvider,
        candidate_commit_sha: str,
        candidate_parent_sha: str | None | Literal[UnsetType.TOKEN] = UNSET,
        origin_stateful_deps: Iterable[str] | None = None,
        origin_patch_id: str | None = None,
        candidate_patch_id: str = "",
        policy: UploadGatePolicy | None = None,
        alpha_rename_verifier: AlphaRenameVerifier | None = None,
        candidate_diff_entries: Sequence[TreeDiffEntry] | None = None,
        prior_hop_count: int = 0,
    ) -> B2InterdiffEvaluation:
        """Evaluates whether `origin_receipt` may carry forward to candidate."""
        if not isinstance(origin_receipt, FormalProofReceipt):
            raise ValueError(f"Expected FormalProofReceipt, got "
                             f"{type(origin_receipt).__name__}.")
        active = policy or UploadGatePolicy()
        state = self._init_eval_state(
            origin_receipt,
            commit_provider=commit_provider,
            candidate_commit_sha=candidate_commit_sha,
            candidate_parent_sha=candidate_parent_sha,
            origin_patch_id=origin_patch_id,
            candidate_patch_id=candidate_patch_id,
            prior_hop_count=prior_hop_count,
        )
        bad_origin = check_origin_eligibility(origin_receipt)
        if bad_origin is not None:
            return state.reject(bad_origin[0], bad_origin[1])
        if state.candidate_commit_sha in (state.origin_commit_sha,
                                          origin_receipt.commit_sha):
            return state.reject(
                "B2_SAME_COMMIT_AS_ORIGIN",
                f"Candidate {state.candidate_commit_sha[:12]} matches origin "
                "receipt SHA.",
                remediation="Use direct cached receipt validation instead.",
            )
        if active.check_origin_reachability:
            miss = check_commit_reachability(
                commit_provider,
                state.origin_commit_sha,
                state.origin_parent_sha,
                state.candidate_commit_sha,
                state.candidate_parent_sha,
                default_hint=REVERIFY_HINT,
            )
            if miss is not None:
                return state.reject(miss[0], miss[1], remediation=miss[2])
        par_rej = check_origin_git_parent(state, commit_provider)
        if par_rej is not None:
            return par_rej
        baseline, base_rej = self._resolve_baseline(
            state,
            origin_receipt,
            commit_provider=commit_provider,
            origin_stateful_deps=origin_stateful_deps,
            policy=active,
        )
        if base_rej is not None or baseline is None:
            return base_rej or state.reject("B2_ORIGIN_DEP_ERROR",
                                            "Unable to resolve origin baseline.")
        if baseline.has_dep_cap_exceeded:
            return state.reject(
                "B2_DEP_CAP_EXCEEDED",
                f"Origin baseline includes {DEP_CAP_EXCEEDED!r}.",
                (DEP_CAP_EXCEEDED,),
            )
        entries = (list_commit_diff_entries(
            commit_provider,
            state.candidate_commit_sha,
            state.candidate_parent_sha,
            detect_renames=active.detect_renames) if candidate_diff_entries
                   is None else tuple(candidate_diff_entries))
        origin_old = frozenset(
            d.old_path
            for d in origin_receipt.coverage_map.dispositions.values()
            if d.old_path)
        partitions = build_candidate_partitions(baseline, entries, origin_old)
        state.origin_surface = partitions.origin_surface
        state.cand_changed = partitions.cand_changed
        state.unchecked = partitions.unchecked
        meta_rej = check_origin_metadata_and_renames(
            state,
            origin_receipt,
            baseline,
            entries,
            origin_surface=partitions.origin_surface,
        )
        if meta_rej is not None:
            return meta_rej
        dep_rej = self._check_candidate_deps(state, commit_provider, baseline,
                                             active)
        if dep_rej is not None:
            return dep_rej
        interdiff_map, inter_rej = self._prepare_interdiff_map(
            state, commit_provider, baseline, partitions, entries, origin_old,
            active)
        if inter_rej is not None:
            return inter_rej
        p1_rej = evaluate_origin_surface_partition(
            state,
            origin_receipt,
            origin_surface=partitions.origin_surface,
            origin_stateful_files=baseline.origin_stateful_files,
            commit_provider=commit_provider,
            interdiff_map=interdiff_map,
            policy=active,
            normalizer=self.normalizer,
            alpha_rename_verifier=alpha_rename_verifier,
        )
        if p1_rej is not None:
            return p1_rej
        p2_rej = evaluate_unchecked_candidate_partition(
            state,
            unchecked=partitions.unchecked,
            commit_provider=commit_provider,
            entries=entries,
            policy=active,
        )
        if p2_rej is not None:
            return p2_rej
        return state.approve()


__all__ = ["B2InterdiffGate"]
