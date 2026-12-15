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
"""Pure zero-I/O helpers and accumulator state for `B2InterdiffGate`."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Final

from core.errors import FormalGateError
from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    TreeDiffEntry,
)
from lib.formal.diff_token_normalizer import LanguageTokenNormalizer
from lib.formal.receipt_b2_validator import (
    check_b2_origin_eligibility,
    is_commit_reachable,
)
from lib.formal.receipt_schema import (
    B2CarryForwardDecision,
    FormalProofReceipt,
    VerifiedMode,
)
from lib.formal.upload_gate_blobs import compare_commit_blobs_for_fast_skip
from lib.formal.upload_gate_chain import resolve_single_parent_oid
from lib.formal.upload_gate_results import (
    B2FileEvaluation,
    B2InterdiffEvaluation,
)
from lib.formal.upload_gate_types import CommitHistoryProvider, LinePair

__PURE_ZERO_IO__: Final[bool] = True

REVERIFY_HINT: Final[str] = (
    "Run direct formal verification against the candidate commit SHA.")


@dataclass
class B2EvalState:
    """Internal mutable accumulator for one `B2InterdiffGate.evaluate` run."""

    origin_commit_sha: str
    candidate_commit_sha: str
    origin_parent_sha: str | None
    candidate_parent_sha: str | None
    hop_count: int
    origin_patch_id: str = ""
    candidate_patch_id: str = ""
    origin_aggregate_mode: VerifiedMode = "state_transition_proof"
    evals: list[B2FileEvaluation] = field(default_factory=list)
    post_pairs: dict[str, tuple[LinePair, ...]] = field(default_factory=dict)
    pre_pairs: dict[str, tuple[LinePair, ...]] = field(default_factory=dict)
    closure: frozenset[str] = frozenset()
    origin_surface: frozenset[str] = frozenset()
    unchecked: frozenset[str] = frozenset()
    cand_changed: frozenset[str] = frozenset()

    def _build_evaluation(
        self,
        decision: B2CarryForwardDecision,
        *,
        error_code: str = "",
        remediation: str = "",
    ) -> B2InterdiffEvaluation:
        return B2InterdiffEvaluation(
            decision=decision,
            origin_commit_sha=self.origin_commit_sha,
            candidate_commit_sha=self.candidate_commit_sha,
            origin_parent_sha=self.origin_parent_sha,
            candidate_parent_sha=self.candidate_parent_sha,
            error_code=error_code,
            remediation=remediation,
            origin_patch_id=self.origin_patch_id,
            candidate_patch_id=self.candidate_patch_id,
            origin_aggregate_mode=self.origin_aggregate_mode,
            file_evaluations=tuple(self.evals),
            aligned_post_pairs_by_file=self.post_pairs,
            aligned_pre_pairs_by_file=self.pre_pairs,
            sensitivity_closure=self.closure,
            origin_surface_files=self.origin_surface,
            unchecked_candidate_files=self.unchecked,
            candidate_changed_files=self.cand_changed,
        )

    def reject(
        self,
        error_code: str,
        reason: str,
        conflicting_paths: Iterable[str] = (),
        *,
        remediation: str = REVERIFY_HINT,
    ) -> B2InterdiffEvaluation:
        """Builds a fail-closed rejected `B2InterdiffEvaluation`."""
        decision = B2CarryForwardDecision(
            allowed=False,
            invalidation_reason=reason,
            conflicting_dependency_paths=tuple(sorted(set(conflicting_paths))),
            origin_parent_sha=self.origin_parent_sha,
            candidate_parent_sha=self.candidate_parent_sha,
            hop_count=self.hop_count,
        )
        return self._build_evaluation(
            decision,
            error_code=error_code,
            remediation=remediation,
        )

    def approve(self) -> B2InterdiffEvaluation:
        """Builds an approved `B2InterdiffEvaluation`."""
        decision = B2CarryForwardDecision(
            allowed=True,
            origin_parent_sha=self.origin_parent_sha,
            candidate_parent_sha=self.candidate_parent_sha,
            hop_count=self.hop_count,
        )
        return self._build_evaluation(decision)


def check_upstream_rebase_equivalence(
    state: B2EvalState,
    provider: CommitFileProvider,
    origin_parent_sha: str,
    candidate_parent_sha: str,
    *,
    max_tokenize_bytes: int,
    detect_renames: bool,
    normalizer: LanguageTokenNormalizer | None,
) -> B2InterdiffEvaluation | None:
    """Checks upstream `origin_parent..candidate_parent` over `state.closure`."""
    try:
        upstream_entries = provider.diff_trees(
            origin_parent_sha,
            candidate_parent_sha,
            detect_renames=detect_renames,
        )
    except CommitFileProviderError as exc:
        return state.reject(
            "B2_UPSTREAM_DIFF_ERROR",
            f"Unable to diff upstream parents {origin_parent_sha[:12]}.."
            f"{candidate_parent_sha[:12]}: {exc.message}",
        )
    touched = [
        entry for entry in upstream_entries
        if (entry.new_path in state.closure) or
        (entry.old_path in state.closure)
    ]
    for entry in touched:
        fp = entry.path
        if entry.status in ("A", "D", "R", "C", "T") or (entry.old_path
                                                         != entry.new_path):
            detail = (f"Upstream rebase {entry.status!r} structurally changed "
                      f"closure path {fp!r} between parents.")
            state.evals.append(
                B2FileEvaluation(
                    file_path=fp,
                    partition="upstream_rebase",
                    status="rejected",
                    detail=detail,
                    origin_blob_oid=entry.old_blob_oid,
                    candidate_blob_oid=entry.new_blob_oid,
                ))
            return state.reject("B2_UPSTREAM_STRUCTURE_CHANGED", detail, (fp,))
        cmp = compare_commit_blobs_for_fast_skip(
            provider,
            origin_parent_sha,
            candidate_parent_sha,
            fp,
            old_mode=entry.old_mode,
            new_mode=entry.new_mode,
            origin_blob_oid=entry.old_blob_oid,
            candidate_blob_oid=entry.new_blob_oid,
            max_tokenize_bytes=max_tokenize_bytes,
            normalizer=normalizer,
        )
        if not cmp.equivalent:
            code_map = {
                "mode": "B2_UPSTREAM_MODE_CHANGED",
                "read": "B2_UPSTREAM_BLOB_READ_ERROR",
                "executable": "B2_UPSTREAM_EXECUTABLE_DELTA",
            }
            detail = (
                f"Upstream rebase altered executable content in sensitivity "
                f"closure path {fp!r} ({cmp.fallback_reason})."
                if cmp.error_kind == "executable" else cmp.detail)
            state.evals.append(
                B2FileEvaluation(
                    file_path=fp,
                    partition="upstream_rebase",
                    status="rejected",
                    detail=detail,
                    origin_blob_oid=entry.old_blob_oid,
                    candidate_blob_oid=entry.new_blob_oid,
                    fallback_reason=cmp.fallback_reason,
                ))
            return state.reject(
                code_map.get(cmp.error_kind, "B2_UPSTREAM_EXECUTABLE_DELTA"),
                detail,
                (fp,),
            )
        if cmp.identical_oid:
            state.evals.append(
                B2FileEvaluation(
                    file_path=fp,
                    partition="upstream_rebase",
                    status="identical_oid",
                    origin_blob_oid=entry.old_blob_oid,
                    candidate_blob_oid=entry.new_blob_oid,
                ))
            continue
        state.pre_pairs[fp] = cmp.aligned_line_pairs
        state.evals.append(
            B2FileEvaluation(
                file_path=fp,
                partition="upstream_rebase",
                status="normalized_equivalent",
                detail="Upstream rebase changed comments/formatting only.",
                origin_blob_oid=entry.old_blob_oid,
                candidate_blob_oid=entry.new_blob_oid,
                aligned_line_pairs_count=len(cmp.aligned_line_pairs),
            ))
    return None


def index_mode_entries(
    provider: CommitFileProvider,
    tree_a: str,
    tree_b: str,
    *,
    detect_renames: bool,
) -> tuple[dict[str, TreeDiffEntry], tuple[TreeDiffEntry, ...]]:
    """Diffs `tree_a..tree_b` and indexes entries by new and old paths."""
    entries = provider.diff_trees(tree_a, tree_b, detect_renames=detect_renames)
    by_path: dict[str, TreeDiffEntry] = {}
    for entry in entries:
        if entry.new_path is not None:
            by_path[entry.new_path] = entry
        if entry.old_path is not None and entry.old_path not in by_path:
            by_path[entry.old_path] = entry
    return by_path, entries


def check_origin_eligibility(
    receipt: FormalProofReceipt,) -> tuple[str, str] | None:
    """Returns `(error_code, reason)` when `receipt` cannot anchor `B2`."""
    issues = check_b2_origin_eligibility(receipt, allow_carried=True)
    return (issues[0].code, issues[0].message) if issues else None


def check_commit_reachability(
    provider: CommitFileProvider,
    orig_sha: str,
    orig_par: str | None,
    cand_sha: str,
    cand_par: str | None,
    *,
    default_hint: str,
) -> tuple[str, str, str] | None:
    """Checks local reachability of origin/candidate commits and parents."""
    checks = (
        (orig_sha, "B2_ORIGIN_COMMIT_UNREACHABLE", "Origin commit",
         "Fetch/unshallow origin commit or re-verify."),
        (orig_par, "B2_ORIGIN_PARENT_UNREACHABLE", "Origin parent",
         "Fetch/unshallow origin parent or re-verify."),
        (cand_sha, "B2_CANDIDATE_COMMIT_UNREACHABLE", "Candidate commit",
         default_hint),
        (cand_par, "B2_CANDIDATE_PARENT_UNREACHABLE", "Candidate parent",
         default_hint),
    )
    for oid, code, label, hint in checks:
        if oid is not None and not is_commit_reachable(provider, oid):
            return code, f"{label} {oid[:12]} is unavailable locally.", hint
    return None


def check_origin_git_parent(
    state: B2EvalState,
    provider: CommitFileProvider,
) -> B2InterdiffEvaluation | None:
    """Verifies `state.origin_parent_sha` matches origin's true Git parent."""
    if not isinstance(provider, CommitHistoryProvider):
        return None
    try:
        actual = resolve_single_parent_oid(provider, state.origin_commit_sha)
    except FormalGateError as exc:
        return state.reject(
            exc.error_code or "B2_ORIGIN_PARENT_ERROR",
            exc.message,
            remediation=exc.remediation or REVERIFY_HINT,
        )
    if actual != state.origin_parent_sha:
        return state.reject(
            "B2_ORIGIN_PARENT_MISMATCH",
            f"Origin commit {state.origin_commit_sha[:12]} actual Git parent "
            f"{actual!r} != receipt parent_sha {state.origin_parent_sha!r}.",
        )
    return None


__all__ = [
    "B2EvalState",
    "REVERIFY_HINT",
    "check_commit_reachability",
    "check_origin_eligibility",
    "check_origin_git_parent",
    "check_upstream_rebase_equivalence",
    "index_mode_entries",
]
