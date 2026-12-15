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
"""Upload-gate choke-point facade (`verify_stack_upload_receipts`)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Final

from core.actor_policy import ActorPolicy
from core.errors import FormalGateError
from lib.commit_provider_types import CommitFileProvider
from lib.formal.receipt_schema import FormalProofReceipt, StateGateMode
from lib.formal.upload_gate_b2 import B2InterdiffGate
from lib.formal.upload_gate_chain import (
    UNSHALLOW_HINT,
    assert_linear_chain,
    extract_change_key_from_message,
)
from lib.formal.upload_gate_commit import (
    SWARM_REMEDIATION,
    resolve_effective_policy,
    verify_commit_upload_receipt,
)
from lib.formal.upload_gate_results import (
    CommitUploadCheckOutcome,
    StackUploadVerificationResult,
)
from lib.formal.upload_gate_types import (
    AlphaRenameVerdict,
    AlphaRenameVerifier,
    CommitDiffTextProvider,
    CommitMessageProvider,
    CommitUploadStatus,
    RedGreenEvidenceProvider,
    UploadGateCollaborators,
    UploadGatePolicy,
)

__GATE_CLOSURE_ENTRYPOINT__: Final[bool] = True


def _verify_chain_commit(
    commit_provider: CommitFileProvider,
    commit_sha: str,
    *,
    swarm_cache_root: Path,
    policy: UploadGatePolicy,
    change_key: str | None,
    origin_receipt: FormalProofReceipt | None,
    collaborators: UploadGateCollaborators,
    b2_gate: B2InterdiffGate,
    raise_on_error: bool,
) -> CommitUploadCheckOutcome:
    """Verifies one chain commit, reporting gate errors as a blocked outcome."""
    try:
        return verify_commit_upload_receipt(
            commit_provider,
            commit_sha,
            swarm_cache_root=swarm_cache_root,
            policy=policy,
            change_key=change_key,
            origin_receipt=origin_receipt,
            collaborators=collaborators,
            b2_gate=b2_gate,
        )
    except FormalGateError as exc:
        if raise_on_error:
            raise
        return CommitUploadCheckOutcome(
            commit_sha=commit_sha,
            parent_sha=None,
            passed=False,
            status="blocked",
            error_code=exc.error_code or "UPLOAD_GATE_ERROR",
            message=exc.message,
            remediation=exc.remediation or SWARM_REMEDIATION,
        )


def verify_stack_upload_receipts(
    commit_provider: CommitFileProvider,
    base_sha: str | None,
    tip_sha: str,
    *,
    swarm_cache_root: Path,
    actor_policy: ActorPolicy | None = None,
    state_gate_mode: StateGateMode | None = None,
    policy: UploadGatePolicy | None = None,
    origin_receipts_by_commit: Mapping[str, FormalProofReceipt] | None = None,
    change_keys_by_commit: Mapping[str, str] | None = None,
    collaborators: UploadGateCollaborators | None = None,
    raise_on_error: bool = False,
) -> StackUploadVerificationResult:
    """Verifies every linear commit in `base_sha..tip_sha` oldest-first."""
    eff_policy = resolve_effective_policy(
        policy,
        actor_policy=actor_policy,
        state_gate_mode=state_gate_mode,
    )
    collab = collaborators or UploadGateCollaborators()
    gate_mode = eff_policy.state_gate_mode
    try:
        chain = assert_linear_chain(commit_provider, base_sha, tip_sha)
    except FormalGateError as exc:
        if raise_on_error:
            raise
        return StackUploadVerificationResult(
            base_sha=base_sha,
            tip_sha=tip_sha,
            state_gate_mode=gate_mode,
            passed=False,
            error_code=exc.error_code or "INVALID_COMMIT_CHAIN",
            summary=exc.message,
            remediation=exc.remediation or UNSHALLOW_HINT,
        )
    gate = B2InterdiffGate(normalizer=collab.normalizer)
    outcomes: list[CommitUploadCheckOutcome] = []
    for sha in chain:
        origin = (None if origin_receipts_by_commit is None else
                  origin_receipts_by_commit.get(sha))
        c_key = (None if change_keys_by_commit is None else
                 change_keys_by_commit.get(sha))
        outcomes.append(
            _verify_chain_commit(
                commit_provider,
                sha,
                swarm_cache_root=swarm_cache_root,
                policy=eff_policy,
                change_key=c_key,
                origin_receipt=origin,
                collaborators=collab,
                b2_gate=gate,
                raise_on_error=raise_on_error,
            ))
    failed = [o for o in outcomes if not o.passed]
    if not failed:
        return StackUploadVerificationResult(
            base_sha=base_sha,
            tip_sha=tip_sha,
            state_gate_mode=gate_mode,
            passed=True,
            commit_shas=chain,
            commit_outcomes=tuple(outcomes),
            summary=(f"Verified {len(outcomes)} linear commit(s) in "
                     f"mode={gate_mode}."),
        )
    first_fail = failed[0]
    summary = (f"{len(failed)}/{len(outcomes)} commit(s) failed upload "
               f"verification (first: {first_fail.commit_sha[:12]} "
               f"{first_fail.error_code}): {first_fail.message}")
    result = StackUploadVerificationResult(
        base_sha=base_sha,
        tip_sha=tip_sha,
        state_gate_mode=gate_mode,
        passed=False,
        commit_shas=chain,
        commit_outcomes=tuple(outcomes),
        error_code=first_fail.error_code or "UPLOAD_GATE_BLOCKED",
        summary=summary,
        remediation=first_fail.remediation or SWARM_REMEDIATION,
    )
    if raise_on_error:
        result.raise_for_failures()
    return result


__all__ = [
    "AlphaRenameVerdict",
    "AlphaRenameVerifier",
    "CommitDiffTextProvider",
    "CommitMessageProvider",
    "CommitUploadCheckOutcome",
    "CommitUploadStatus",
    "RedGreenEvidenceProvider",
    "SWARM_REMEDIATION",
    "StackUploadVerificationResult",
    "UploadGateCollaborators",
    "UploadGatePolicy",
    "extract_change_key_from_message",
    "resolve_effective_policy",
    "verify_commit_upload_receipt",
    "verify_stack_upload_receipts",
]
