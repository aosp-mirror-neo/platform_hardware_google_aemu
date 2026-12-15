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
"""Fail-closed 2-axis `ActorPolicy` lattice for `emu-dev-cli` (`:emu_core`).

Public facade combining the 3-way kernel UID partition (`HostUidClassification`),
active credential probe (`CredentialProbeRoots` / `probe_credentials`), and the
orthogonal monotonic product lattice:
  - `can_mutate_remote`: `False < True` (restrict-only: `True -> False`)
  - `state_gate_mode`: `ADVISORY < ENFORCE` (restrict-only: `ADVISORY -> ENFORCE`)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from core.actor_credentials import (
    CredentialEvidence,
    CredentialProbeRoots,
    DEFAULT_CAPSULE_LFA_ROLE_FILE,
    DEFAULT_GOOGLE_DATA_DIR,
    DEFAULT_LOAS_CCACHE_DIRS,
    DEFAULT_LOAS_CRED_CACHE_DIRS,
    DEFAULT_ONEPLATFORM_SSO_BIN,
    DEFAULT_SSO_CCACHE_DIRS,
    ENV_LOAS2_CORP_CREDENTIALS,
    ENV_LOAS2_PROD_CREDENTIALS,
    probe_credentials,
)
from core.actor_policy_resolver import (
    ENV_ALLOW_REVIEW_FINDINGS,
    ENV_DISABLE_REMOTE_MUTATION,
    ENV_ENFORCE_FORMAL_STATE_GATE,
    ENV_SKIP_REVIEW_SWARM,
    ENV_STAGE0_ONLY_MAX_CODE_LINES,
    ERROR_CODE_GATE_BYPASS_BLOCKED,
    ERROR_CODE_GIT_POLICY_DENIED,
    ERROR_CODE_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
    REVIEW_VERDICT_GERRIT_FILENAME,
    REVIEW_VERDICT_LOCAL_FILENAME,
    TEST_POLICY_DEFAULTS,
    address_review_workflow_for_actor,
    coerce_state_gate_mode_value,
    compute_actor_lattice_inputs,
    compute_monotonic_override_pair,
    find_blocked_gate_bypasses,
    is_env_flag_enabled,
    review_verdict_filename_for_actor,
    validate_no_gate_bypass,
)
from core.actor_principal import (
    ENG_ROLE_AGENT_PREFIXES,
    HostUidClassification,
    MIN_HUMAN_UID,
    NON_HUMAN_ACCOUNT_NAMES,
    PrincipalResolution,
    ROLE_AGENT_PREFIXES,
    UidLookup,
    UidProvider,
    default_lookup_uid_name,
    default_uid_provider,
    is_engineering_agent_principal,
    is_role_agent_principal,
    normalize_principal_name,
    resolve_host_principal,
)
from core.errors import AuthError
from core.git_argv import ParsedGitInvocation, ParsedRepoInvocation


class ActorKind(str, Enum):
    """Canonical resolved actor identity kind."""

    HUMAN = "human_interactive"
    AUTONOMOUS_AGENT = "autonomous_agent"
    GROUP_AGENT = "group_agent"
    CORP_AGENT_ENG = "corp_agent_eng"
    CORP_AGENT_OTHER = "corp_agent_other"
    AMBIGUOUS = "ambiguous"


class StateGateMode(str, Enum):
    """Formal state-verification gate mode (`ADVISORY < ENFORCE`)."""

    ADVISORY = "ADVISORY"
    ENFORCE = "ENFORCE"


@runtime_checkable
class PrePushHook(Protocol):
    """Hook invoked once per non-dry-run `git push` or `repo upload`."""

    def __call__(
        self,
        invocation: ParsedGitInvocation | ParsedRepoInvocation,
        actor_policy: ActorPolicy,
        *,
        cwd: Path | str | None = None,
    ) -> None:
        """Validates push preconditions or raises `EmuCliError` to abort."""


def _coerce_mode(raw: StateGateMode | str) -> StateGateMode:
    if isinstance(raw, StateGateMode):
        return raw
    return StateGateMode(coerce_state_gate_mode_value(raw))


@dataclass(frozen=True)
class ActorPolicy:
    """Immutable 2-axis product-lattice policy (`can_mutate_remote`, `state_gate_mode`).

    Satisfies `core.git_argv_policy.SupportsRemoteMutationPolicy` structurally
    via `.can_mutate_remote: bool`.
    """

    actor_kind: ActorKind
    can_mutate_remote: bool
    state_gate_mode: StateGateMode
    principal: PrincipalResolution
    credential_sources: tuple[str, ...] = ()
    matched_role_principals: tuple[str, ...] = ()
    matched_human_principals: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    remote_mutation_disabled: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.actor_kind, ActorKind):
            raise TypeError(f"actor_kind must be ActorKind, got "
                            f"{type(self.actor_kind).__name__}.")
        if type(self.can_mutate_remote) is not bool:
            raise TypeError(
                f"can_mutate_remote must be an exact bool, got {type(self.can_mutate_remote).__name__}.")
        if type(self.remote_mutation_disabled) is not bool:
            raise TypeError(
                f"remote_mutation_disabled must be an exact bool, got {type(self.remote_mutation_disabled).__name__}.")
        if self.remote_mutation_disabled and self.can_mutate_remote:
            raise ValueError("can_mutate_remote=True conflicts with remote_mutation_disabled=True; pass can_mutate_remote=False.")
        object.__setattr__(self, "state_gate_mode",
                           _coerce_mode(self.state_gate_mode))
        for attr in ("credential_sources", "matched_role_principals",
                     "matched_human_principals", "reasons"):
            vals = tuple(str(v) for v in getattr(self, attr) if v)
            object.__setattr__(self, attr, vals)

    @property
    def policy_tier(self) -> str:
        """Returns `'autonomous_agent'` when mutable else `'human_interactive'`."""
        return ("autonomous_agent"
                if self.can_mutate_remote else "human_interactive")

    @property
    def is_autonomous_agent(self) -> bool:
        """Returns True iff this actor may perform remote mutations."""
        return self.can_mutate_remote

    @property
    def is_enforce(self) -> bool:
        """Returns True when `state_gate_mode == StateGateMode.ENFORCE`."""
        return self.state_gate_mode == StateGateMode.ENFORCE

    @property
    def is_advisory(self) -> bool:
        """Returns True when `state_gate_mode == StateGateMode.ADVISORY`."""
        return self.state_gate_mode == StateGateMode.ADVISORY

    @property
    def is_verified_human(self) -> bool:
        """Returns True strictly for verified unprivileged human POSIX UIDs."""
        return self.principal.is_verified_human

    @property
    def can_review_gerrit(self) -> bool:
        """Returns True when `notify=OWNER`-scoped Gerrit review ops are allowed.

        Verified autonomous role agents (`can_mutate_remote=True`) and verified
        interactive human sessions (`ActorKind.HUMAN`) may perform allowlisted
        non-destructive Gerrit review/comment mutations unless explicitly locked
        off via `AEMU_DISABLE_REMOTE_MUTATION=1` / `disable_remote_mutation=True`.
        Ambiguous/privileged identities and role agents failing credential
        verification remain strictly fail-closed.
        """
        if self.remote_mutation_disabled:
            return False
        return self.can_mutate_remote or (
            self.actor_kind == ActorKind.HUMAN and self.is_verified_human)

    @property
    def principal_name(self) -> str | None:
        """Returns the verified kernel username, or `None` when ambiguous."""
        return self.principal.principal_name

    def with_overrides(
        self,
        *,
        disable_remote_mutation: bool = False,
        enforce_formal_state_gate: bool = False,
        can_mutate_remote: bool | None = None,
        state_gate_mode: StateGateMode | str | None = None,
        reason: str | None = None,
    ) -> ActorPolicy:
        """Returns a new `ActorPolicy` with strictly monotonic narrowing."""
        next_mut, next_mode_v = compute_monotonic_override_pair(
            self.can_mutate_remote,
            self.state_gate_mode.value,
            disable_remote_mutation=disable_remote_mutation,
            enforce_formal_state_gate=enforce_formal_state_gate,
            can_mutate_remote=can_mutate_remote,
            state_gate_mode=state_gate_mode,
        )
        next_mode = StateGateMode(next_mode_v)
        next_disabled = bool(self.remote_mutation_disabled or
                             disable_remote_mutation or
                             can_mutate_remote is False)
        if (next_mut == self.can_mutate_remote and
                next_mode == self.state_gate_mode and
                next_disabled == self.remote_mutation_disabled):
            return self
        extra = (*self.reasons, reason) if reason else self.reasons
        return ActorPolicy(
            actor_kind=self.actor_kind,
            can_mutate_remote=next_mut,
            state_gate_mode=next_mode,
            principal=self.principal,
            credential_sources=self.credential_sources,
            matched_role_principals=self.matched_role_principals,
            matched_human_principals=self.matched_human_principals,
            reasons=extra,
            remote_mutation_disabled=next_disabled,
        )

    def restrict_overrides(
        self,
        *,
        disable_remote_mutation: bool = False,
        enforce_formal_state_gate: bool = False,
        can_mutate_remote: bool | None = None,
        state_gate_mode: StateGateMode | str | None = None,
        reason: str | None = None,
    ) -> ActorPolicy:
        """Alias for `with_overrides` enforcing monotonic narrowing."""
        return self.with_overrides(
            disable_remote_mutation=disable_remote_mutation,
            enforce_formal_state_gate=enforce_formal_state_gate,
            can_mutate_remote=can_mutate_remote,
            state_gate_mode=state_gate_mode,
            reason=reason,
        )

    def require_remote_mutation(
        self,
        action: str,
        *,
        remediation: str | None = None,
    ) -> None:
        """Raises `AuthError` if remote mutations are blocked for this actor."""
        if self.can_mutate_remote:
            return
        raise AuthError(
            f"Blocked {action}: remote mutations are disabled for actor "
            f"{self.actor_kind.value!r} "
            f"({self.principal.classification.value}).",
            error_code=ERROR_CODE_POLICY_DENIED,
            remediation=remediation
            or ("Remote review/chat mutations are restricted to verified "
                "autonomous role-agent sessions (`groupagent-*` / "
                "`corpagent-*`)."),
            details={
                "actor_kind": self.actor_kind.value,
                "policy_tier": self.policy_tier,
                "classification": self.principal.classification.value,
                "state_gate_mode": self.state_gate_mode.value,
            },
        )

    def validate_no_gate_bypass(
            self,
            *,
            env: Mapping[str, str] | None = None,
            skip_review_swarm: bool = False,
            cli_args: Sequence[str] = (),
    ) -> None:
        """Rejects silent gate bypasses when `state_gate_mode == ENFORCE`."""
        validate_no_gate_bypass(
            self,
            env=env,
            skip_review_swarm=skip_review_swarm,
            cli_args=cli_args,
        )

    def to_dict(self) -> dict[str, Any]:
        """Returns a non-secret JSON-serializable audit dictionary."""
        return {
            "actor_kind": self.actor_kind.value,
            "policy_tier": self.policy_tier,
            "can_mutate_remote": self.can_mutate_remote,
            "can_review_gerrit": self.can_review_gerrit,
            "remote_mutation_disabled": self.remote_mutation_disabled,
            "state_gate_mode": self.state_gate_mode.value,
            "classification": self.principal.classification.value,
            "principal_name": self.principal_name,
            "credential_sources": list(self.credential_sources),
            "reasons": list(self.reasons),
        }

    @classmethod
    def for_testing(
            cls,
            *,
            actor_kind: ActorKind = ActorKind.HUMAN,
            can_mutate_remote: bool | None = None,
            state_gate_mode: StateGateMode | str | None = None,
            username: str | None = None,
            uid: int | None = None,
            classification: HostUidClassification | None = None,
            reasons: Sequence[str] = (),
            remote_mutation_disabled: bool = False,
    ) -> ActorPolicy:
        """Builds a deterministic `ActorPolicy` with zero host I/O."""
        d_mut, d_mode, d_cls, d_uid, d_user = TEST_POLICY_DEFAULTS[
            actor_kind.value]
        eff_mode = (StateGateMode(d_mode) if state_gate_mode is None else
                    _coerce_mode(state_gate_mode))
        principal = PrincipalResolution(
            uid=d_uid if uid is None else uid,
            kernel_username=d_user if username is None else username,
            classification=d_cls if classification is None else classification,
            reason="ActorPolicy.for_testing",
        )
        eff_mut = (False if remote_mutation_disabled else
                   d_mut) if can_mutate_remote is None else can_mutate_remote
        return cls(
            actor_kind=actor_kind,
            can_mutate_remote=eff_mut,
            state_gate_mode=eff_mode,
            principal=principal,
            reasons=tuple(reasons) or ("Synthetic testing actor policy.",),
            remote_mutation_disabled=remote_mutation_disabled,
        )


def resolve_actor_policy(
    *,
    env: Mapping[str, str] | None = None,
    uid_provider: UidProvider | None = None,
    uid_lookup: UidLookup | None = None,
    probe_roots: CredentialProbeRoots | None = None,
    enforce_formal_state_gate: bool = False,
    disable_remote_mutation: bool = False,
) -> ActorPolicy:
    """Computes fail-closed `ActorPolicy` from kernel UID and credentials."""
    active_env = os.environ if env is None else env
    principal, evidence, kind_v, can_mut, mode_v, reasons = (
        compute_actor_lattice_inputs(
            env=active_env,
            uid_provider=uid_provider,
            uid_lookup=uid_lookup,
            probe_roots=probe_roots,
        ))
    policy = ActorPolicy(
        actor_kind=ActorKind(kind_v),
        can_mutate_remote=can_mut,
        state_gate_mode=StateGateMode(mode_v),
        principal=principal,
        credential_sources=evidence.active_sources,
        matched_role_principals=tuple(sorted(evidence.role_principals)),
        matched_human_principals=tuple(sorted(evidence.human_principals)),
        reasons=reasons,
    )
    want_enforce = enforce_formal_state_gate or is_env_flag_enabled(
        active_env, ENV_ENFORCE_FORMAL_STATE_GATE)
    want_disable = disable_remote_mutation or is_env_flag_enabled(
        active_env, ENV_DISABLE_REMOTE_MUTATION)
    if want_enforce or want_disable:
        notes = []
        if want_enforce:
            notes.append("Narrowed state_gate_mode to ENFORCE.")
        if want_disable:
            notes.append("Narrowed can_mutate_remote to False.")
        policy = policy.with_overrides(
            enforce_formal_state_gate=want_enforce,
            disable_remote_mutation=want_disable,
            reason=" ".join(notes),
        )
    return policy


def resolve_expected_review_verdict_filename(
    actor_policy: ActorPolicy | None = None,
) -> Literal["local_review_verdict.json", "gerrit_review_payload.json"]:
    """Returns review verdict filename keyed on `can_mutate_remote`."""
    p = resolve_actor_policy() if actor_policy is None else actor_policy
    return review_verdict_filename_for_actor(p.can_mutate_remote)


def resolve_address_review_workflow_name(
    actor_policy: ActorPolicy | None = None,
) -> Literal["address-review", "address-review-local"]:
    """Returns `address-review*` workflow name keyed on `can_review_gerrit`."""
    p = resolve_actor_policy() if actor_policy is None else actor_policy
    return address_review_workflow_for_actor(p.can_review_gerrit)


__all__ = [
    "ActorKind",
    "ActorPolicy",
    "CredentialEvidence",
    "CredentialProbeRoots",
    "DEFAULT_CAPSULE_LFA_ROLE_FILE",
    "DEFAULT_GOOGLE_DATA_DIR",
    "DEFAULT_LOAS_CCACHE_DIRS",
    "DEFAULT_LOAS_CRED_CACHE_DIRS",
    "DEFAULT_ONEPLATFORM_SSO_BIN",
    "DEFAULT_SSO_CCACHE_DIRS",
    "ENG_ROLE_AGENT_PREFIXES",
    "ENV_ALLOW_REVIEW_FINDINGS",
    "ENV_DISABLE_REMOTE_MUTATION",
    "ENV_ENFORCE_FORMAL_STATE_GATE",
    "ENV_LOAS2_CORP_CREDENTIALS",
    "ENV_LOAS2_PROD_CREDENTIALS",
    "ENV_SKIP_REVIEW_SWARM",
    "ENV_STAGE0_ONLY_MAX_CODE_LINES",
    "ERROR_CODE_GATE_BYPASS_BLOCKED",
    "ERROR_CODE_GIT_POLICY_DENIED",
    "ERROR_CODE_POLICY_DENIED",
    "ERROR_CODE_PUSH_OPTION_DENIED",
    "HostUidClassification",
    "MIN_HUMAN_UID",
    "NON_HUMAN_ACCOUNT_NAMES",
    "PrePushHook",
    "PrincipalResolution",
    "ROLE_AGENT_PREFIXES",
    "StateGateMode",
    "UidLookup",
    "UidProvider",
    "default_lookup_uid_name",
    "default_uid_provider",
    "find_blocked_gate_bypasses",
    "is_engineering_agent_principal",
    "is_role_agent_principal",
    "normalize_principal_name",
    "probe_credentials",
    "REVIEW_VERDICT_GERRIT_FILENAME",
    "REVIEW_VERDICT_LOCAL_FILENAME",
    "resolve_actor_policy",
    "resolve_address_review_workflow_name",
    "resolve_expected_review_verdict_filename",
    "resolve_host_principal",
    "validate_no_gate_bypass",
]
