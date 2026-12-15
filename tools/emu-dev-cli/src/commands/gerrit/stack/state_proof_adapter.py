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
"""Thin `PreUploadCheck` adapter delegating to `lib.formal.upload_gate`."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Final

from commands.gerrit.stack.pre_upload_types import (
    Finding,
    PreUploadCheck,
    PreUploadTarget,
    Severity,
)
from commands.harness.ledger import get_harness_base_dir
from core.actor_policy import ActorPolicy, resolve_actor_policy
from core.errors import FormalGateError
from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    GitBlobCommitFileProvider,
)
from lib.formal.receipt_schema import (
    FormalProofReceipt,
    REVIEW_SWARM_SUBDIR,
    StateGateMode,
)
from lib.formal.upload_gate import (
    CommitUploadCheckOutcome,
    SWARM_REMEDIATION,
    UploadGateCollaborators,
    UploadGatePolicy,
    extract_change_key_from_message,
    resolve_effective_policy,
    verify_commit_upload_receipt,
)
from lib.git_primitives import GitRefSnapshotError

CHECK_STATE_PROOF_RECEIPT: Final[str] = "state-proof-receipt"

# Gate errors that only mean a commit's history cannot be verified locally.
# `ADVISORY` mode reports them as warnings; any other `FormalGateError` (such
# as receipt cache symlink or path containment) blocks in every mode.
_UNVERIFIABLE_HISTORY_ERROR_CODES: Final[frozenset[str]] = frozenset({
    "MERGE_COMMIT_IN_CHAIN",
    "SHALLOW_HISTORY_BOUNDARY",
})


def default_swarm_cache_root() -> Path:
    """Returns the default `review-swarm` cache directory under harness dir."""
    return get_harness_base_dir() / REVIEW_SWARM_SUBDIR


def _resolve_git_checkout(repo_root: Path | None) -> Path | None:
    if repo_root is None:
        return None
    try:
        if repo_root.is_dir() and (repo_root / ".git").exists():
            return repo_root
    except OSError:
        return None
    return None


def _primary_finding_path(outcome: CommitUploadCheckOutcome) -> str:
    if (outcome.state_surface_verdict is not None and
            outcome.state_surface_verdict.stateful_files):
        return sorted(outcome.state_surface_verdict.stateful_files)[0]
    if outcome.validation_result and outcome.validation_result.issues:
        return outcome.validation_result.issues[0].file_path
    return ""


def _outcome_to_findings(
    check_name: str,
    outcome: CommitUploadCheckOutcome,
) -> list[Finding]:
    """Translates a `CommitUploadCheckOutcome` to pre-upload `Finding`s."""
    if not outcome.hygiene_ok:
        remediation = (
            outcome.remediation or "Register every non-empty formal spec in "
            "docs/verification/verification_manifest.json or remove stray "
            "or 0-byte specs.")
        if outcome.stray_spec_paths:
            return [
                Finding(
                    check=check_name,
                    severity=Severity.ERROR,
                    message=(outcome.message or
                             f"Stray or invalid formal spec {path!r}."),
                    remediation=remediation,
                    path=path,
                ) for path in outcome.stray_spec_paths
            ]
        return [
            Finding(
                check=check_name,
                severity=Severity.ERROR,
                message=outcome.message or "Formal spec hygiene check failed.",
                remediation=remediation,
            )
        ]
    primary_path = _primary_finding_path(outcome)
    if outcome.passed:
        if outcome.status == "advisory_skipped":
            return [
                Finding(
                    check=check_name,
                    severity=Severity.WARNING,
                    message=(outcome.message or
                             "Formal proof receipt missing/advisory "
                             "(advisory mode)."),
                    remediation=outcome.remediation or SWARM_REMEDIATION,
                    path=primary_path,
                )
            ]
        return []
    return [
        Finding(
            check=check_name,
            severity=Severity.ERROR,
            message=(f"[{outcome.error_code or 'UPLOAD_GATE_BLOCKED'}] "
                     f"{outcome.message}"),
            remediation=outcome.remediation or SWARM_REMEDIATION,
            path=primary_path,
        )
    ]


def _gate_error_to_finding(
    check_name: str,
    exc: FormalGateError,
    gate_mode: StateGateMode,
) -> Finding:
    """Translates a `FormalGateError` raised before any verdict to a `Finding`."""
    is_advisory_warning = (gate_mode == "ADVISORY" and
                           exc.error_code in _UNVERIFIABLE_HISTORY_ERROR_CODES)
    return Finding(
        check=check_name,
        severity=(Severity.WARNING
                  if is_advisory_warning else Severity.ERROR),
        message=f"[{exc.error_code}] {exc.message}",
        remediation=(exc.remediation or
                     "Run 'git fetch --unshallow' or linearize "
                     "the branch with 'git rebase'."),
    )


class StateProofReceiptCheck(PreUploadCheck):
    """Verifies committed SHA formal spec hygiene and cached proof receipts."""

    name: str = CHECK_STATE_PROOF_RECEIPT
    title: str = "Formal state proof receipt"

    def __init__(
        self,
        *,
        commit_provider: CommitFileProvider | None = None,
        swarm_cache_root: Path | None = None,
        actor_policy: ActorPolicy | None = None,
        state_gate_mode: StateGateMode | None = None,
        policy: UploadGatePolicy | None = None,
        origin_receipt: FormalProofReceipt | None = None,
        collaborators: UploadGateCollaborators | None = None,
        enforce_hygiene: bool = True,
    ) -> None:
        self._commit_provider = commit_provider
        self._swarm_cache_root = swarm_cache_root
        self._actor_policy = actor_policy
        self._state_gate_mode = state_gate_mode
        self._policy = policy
        self._origin_receipt = origin_receipt
        self._collaborators = collaborators
        self._enforce_hygiene = enforce_hygiene

    def skip_reason(self, target: PreUploadTarget) -> str:
        """Skips working-tree targets or non-git synthetic target roots."""
        if not target.commit:
            return "requires a committed SHA (skipped for working-tree audit)"
        if (self._commit_provider is None and
                _resolve_git_checkout(target.repo_root) is None):
            return "no on-disk git repository available for proof verification"
        return ""

    def _resolve_gate_policy(self) -> UploadGatePolicy:
        """Joins the actor's gate mode with the caller-requested mode.

        The caller requests `state_gate_mode`, or else the mode of a supplied
        `policy`. The actor policy is always resolved (unless injected), so
        that request can narrow `ADVISORY -> ENFORCE` but can never weaken an
        `ENFORCE` actor.
        """
        requested_mode = self._state_gate_mode
        if requested_mode is None and self._policy is not None:
            requested_mode = self._policy.state_gate_mode
        return resolve_effective_policy(
            self._policy,
            actor_policy=self._actor_policy or resolve_actor_policy(),
            state_gate_mode=requested_mode,
        )

    def run(self, target: PreUploadTarget) -> list[Finding]:
        """Delegates single-commit receipt/hygiene check to `upload_gate`."""
        if not target.commit:
            return []
        provider = self._commit_provider
        if provider is None:
            checkout = _resolve_git_checkout(target.repo_root)
            if checkout is None:
                return []
            try:
                provider = GitBlobCommitFileProvider(checkout)
            except (CommitFileProviderError, GitRefSnapshotError) as exc:
                return [
                    Finding(
                        check=self.name,
                        severity=Severity.ERROR,
                        message=f"[{exc.error_code}] {exc.message}",
                        remediation=exc.remediation or
                        "Verify the Git repository checkout is readable.",
                    )
                ]
        base_collab = self._collaborators or UploadGateCollaborators()
        collab = (replace(
            base_collab,
            commit_message_provider=lambda _sha: target.commit_message,
        ) if (base_collab.commit_message_provider is None and
              target.commit_message is not None) else base_collab)
        # Fail closed (`ENFORCE`) for errors raised before the mode is resolved.
        gate_mode: StateGateMode = "ENFORCE"
        try:
            cache_root = (default_swarm_cache_root() if self._swarm_cache_root
                          is None else self._swarm_cache_root)
            gate_policy = self._resolve_gate_policy()
            gate_mode = gate_policy.state_gate_mode
            change_key = extract_change_key_from_message(target.commit_message)
            outcome = verify_commit_upload_receipt(
                provider,
                target.commit,
                swarm_cache_root=cache_root,
                policy=gate_policy,
                change_key=change_key,
                origin_receipt=self._origin_receipt,
                collaborators=collab,
                enforce_hygiene=self._enforce_hygiene,
            )
        except FormalGateError as exc:
            return [_gate_error_to_finding(self.name, exc, gate_mode)]
        except OSError as exc:
            return [
                Finding(
                    check=self.name,
                    severity=Severity.ERROR,
                    message=f"[CACHE_IO_ERROR] {exc}",
                    remediation="Verify the receipt cache directory and "
                    "repository filesystem are accessible.",
                )
            ]
        return _outcome_to_findings(self.name, outcome)


__all__ = [
    "CHECK_STATE_PROOF_RECEIPT",
    "StateProofReceiptCheck",
    "default_swarm_cache_root",
]
