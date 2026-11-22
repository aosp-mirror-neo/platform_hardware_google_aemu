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
"""Shared `ActorPolicy` enforcement helpers for Gerrit clients and commands."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from core.actor_policy import (
    ActorPolicy,
    ERROR_CODE_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
    StateGateMode,
    resolve_actor_policy,
)
from core.errors import AuthError, FormalGateError
from core.git_argv import validate_push_options_for_actor

GERRIT_MUTATION_REMEDIATION = (
    "Remote Gerrit mutations are blocked for human or ambiguous sessions. "
    "Human engineers: apply review actions in the Gerrit web UI or run manually. "
    "Automated agents: execute from a verified autonomous role-agent session "
    "(`groupagent-*` / `corpagent-*`)."
)
CHANGE_EDIT_GATE_REMEDIATION = (
    "Server-side Gerrit change-edit APIs bypass local commit verification and "
    "are blocked under StateGateMode.ENFORCE. Commit changes locally and push "
    "via 'emu-dev-cli gerrit stack sync' or 'repo upload'."
)
UPLOAD_POLICY_REMEDIATION = (
    "When remote mutations are restricted, only safe upload push options "
    "(`nokeycheck`, `notify=NONE`, `notify=OWNER`, `label=Presubmit-Ready+1`) "
    "are permitted. Remove disallowed push options or run from an autonomous "
    "role-agent session."
)
AUTONOMOUS_UPLOAD_POLICY_REMEDIATION = (
    "Automated uploads cannot submit changes directly. Remove disallowed push "
    "options such as 'submit' and upload for review instead."
)
STAGE_ONLY_POLICY_REMEDIATION = (
    "Staging Gerrit review replies with '--stage-only' requires a verified "
    "human or autonomous role-agent session with review access enabled "
    "(unset AEMU_DISABLE_REMOTE_MUTATION if set)."
)
GERRIT_REVIEW_REMEDIATION = (
    "Interactive Gerrit review actions require a verified human or autonomous "
    "role-agent session (`can_review_gerrit`). Unset "
    "`AEMU_DISABLE_REMOTE_MUTATION` on a verified account or authenticate as "
    "an authorized role agent (`groupagent-*` / `corpagent-*`)."
)


def _narrow_actor_policy(
    bound_policy: ActorPolicy,
    override_policy: ActorPolicy,
) -> ActorPolicy:
    """Computes the monotonic meet of `bound_policy` and `override_policy`.

    Never widens `can_mutate_remote`, `can_review_gerrit`, or `state_gate_mode`,
    and preserves unlocked `ActorKind.HUMAN` review access when combining two
    policies that both permit `can_review_gerrit`.
    """
    if override_policy is bound_policy:
        return bound_policy
    if (
        bound_policy.can_mutate_remote
        and not bound_policy.remote_mutation_disabled
        and not override_policy.can_mutate_remote
        and override_policy.can_review_gerrit
    ):
        return override_policy.with_overrides(
            enforce_formal_state_gate=bound_policy.is_enforce,
            reason="Monotonic narrowing from explicit actor_policy.",
        )
    should_disable = (
        override_policy.remote_mutation_disabled
        or (bound_policy.can_mutate_remote and not override_policy.can_mutate_remote)
        or (bound_policy.can_review_gerrit and not override_policy.can_review_gerrit)
    )
    return bound_policy.with_overrides(
        disable_remote_mutation=should_disable,
        enforce_formal_state_gate=override_policy.is_enforce,
        reason="Monotonic narrowing from explicit actor_policy.",
    )


def resolve_effective_actor_policy(
    actor_policy: ActorPolicy | None = None,
    *,
    ctx: Any | None = None,
) -> ActorPolicy:
    """Returns effective `ActorPolicy`, monotonically narrowed across `ctx` and override.

    When both `actor_policy` and `ctx.actor_policy` are present, `actor_policy`
    only restricts `ctx.actor_policy` further (it never relaxes
    `can_mutate_remote`, `can_review_gerrit`, or `state_gate_mode`). Falls back
    to `resolve_actor_policy()` when neither is set.
    """
    if actor_policy is not None and not isinstance(actor_policy, ActorPolicy):
        raise TypeError(
            "actor_policy must be an ActorPolicy instance or None, got "
            f"{type(actor_policy).__name__}."
        )
    raw_ctx = getattr(ctx, "actor_policy", None) if ctx is not None else None
    ctx_policy = raw_ctx if isinstance(raw_ctx, ActorPolicy) else None
    if ctx_policy is not None and actor_policy is not None:
        return _narrow_actor_policy(ctx_policy, actor_policy)
    if actor_policy is not None:
        return actor_policy
    if ctx_policy is not None:
        return ctx_policy
    return resolve_actor_policy()


def require_gerrit_review_action(
    action: str,
    *,
    actor_policy: ActorPolicy | None = None,
    ctx: Any | None = None,
    remediation: str | None = None,
) -> ActorPolicy:
    """Enforces `can_review_gerrit` fail-closed for `notify=OWNER` review actions.

    Permits verified autonomous role agents (`can_mutate_remote=True`) and
    unlocked verified interactive human sessions (`ActorKind.HUMAN`). Rejects
    locked sessions (`remote_mutation_disabled=True`), ambiguous/privileged
    identities, and role agents failing credential verification with `AuthError`.
    """
    policy = resolve_effective_actor_policy(actor_policy, ctx=ctx)
    if policy.can_review_gerrit:
        return policy
    detail = (
        "disabled via AEMU_DISABLE_REMOTE_MUTATION"
        if policy.remote_mutation_disabled
        else policy.principal.classification.value
    )
    raise AuthError(
        f"Blocked {action}: interactive Gerrit review actions are disabled for "
        f"actor {policy.actor_kind.value!r} ({detail}).",
        error_code=ERROR_CODE_POLICY_DENIED,
        remediation=remediation or GERRIT_REVIEW_REMEDIATION,
        details={
            "action": action,
            "actor_kind": policy.actor_kind.value,
            "policy_tier": policy.policy_tier,
            "classification": policy.principal.classification.value,
            "state_gate_mode": policy.state_gate_mode.value,
            "can_review_gerrit": False,
            "remote_mutation_disabled": policy.remote_mutation_disabled,
        },
    )


def require_gerrit_remote_mutation(
    action: str,
    *,
    actor_policy: ActorPolicy | None = None,
    ctx: Any | None = None,
    remediation: str | None = None,
) -> ActorPolicy:
    """Enforces `can_mutate_remote` fail-closed for a Gerrit/Chat remote mutation."""
    policy = resolve_effective_actor_policy(actor_policy, ctx=ctx)
    policy.require_remote_mutation(
        action,
        remediation=remediation or GERRIT_MUTATION_REMEDIATION,
    )
    return policy


def require_change_edit_policy(
    action: str,
    *,
    actor_policy: ActorPolicy | None = None,
    ctx: Any | None = None,
) -> ActorPolicy:
    """Enforces `can_mutate_remote` and blocks Gerrit change-edit APIs under `ENFORCE`."""
    policy = require_gerrit_remote_mutation(
        action,
        actor_policy=actor_policy,
        ctx=ctx,
    )
    if policy.state_gate_mode == StateGateMode.ENFORCE:
        raise FormalGateError(
            f"Blocked {action}: server-side Gerrit change-edit APIs are "
            "prohibited when state_gate_mode is 'ENFORCE'.",
            error_code=ERROR_CODE_POLICY_DENIED,
            remediation=CHANGE_EDIT_GATE_REMEDIATION,
            details={
                "action": action,
                "actor_kind": policy.actor_kind.value,
                "state_gate_mode": policy.state_gate_mode.value,
            },
        )
    return policy


def enforce_upload_policy(
    *,
    presubmit: bool = True,
    notify: str = "OWNER",
    extra_options: Sequence[str] = (),
    actor_policy: ActorPolicy | None = None,
    ctx: Any | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[ActorPolicy, str, tuple[str, ...]]:
    """Validates `repo upload` push options and gate-bypass flags against `ActorPolicy`."""
    policy = resolve_effective_actor_policy(actor_policy, ctx=ctx)
    policy.validate_no_gate_bypass(env=env)
    clean_notify = ("" if notify is None else str(notify).strip()) or "OWNER"
    if clean_notify.upper() in {"NONE", "OWNER"}:
        clean_notify = clean_notify.upper()
    cleaned_extra = tuple(
        str(opt).strip() for opt in extra_options if str(opt).strip()
    )
    options: list[str] = ["nokeycheck", f"notify={clean_notify}"]
    if presubmit:
        options.append("label=Presubmit-Ready+1")
    options.extend(cleaned_extra)
    decision = validate_push_options_for_actor(options, actor_policy=policy)
    if not decision.allowed:
        reason = (
            decision.reasons[0]
            if decision.reasons
            else "Disallowed Gerrit upload push option."
        )
        remediation = (
            AUTONOMOUS_UPLOAD_POLICY_REMEDIATION
            if policy.can_mutate_remote
            else UPLOAD_POLICY_REMEDIATION
        )
        raise AuthError(
            f"Blocked Gerrit upload: {reason}",
            error_code=ERROR_CODE_PUSH_OPTION_DENIED,
            remediation=remediation,
            details={
                "actor_kind": policy.actor_kind.value,
                "rejected_options": list(decision.rejected_options),
                "notify": clean_notify,
            },
        )
    return (policy, clean_notify, cleaned_extra)


__all__ = [
    "AUTONOMOUS_UPLOAD_POLICY_REMEDIATION",
    "CHANGE_EDIT_GATE_REMEDIATION",
    "GERRIT_MUTATION_REMEDIATION",
    "GERRIT_REVIEW_REMEDIATION",
    "STAGE_ONLY_POLICY_REMEDIATION",
    "UPLOAD_POLICY_REMEDIATION",
    "enforce_upload_policy",
    "require_change_edit_policy",
    "require_gerrit_remote_mutation",
    "require_gerrit_review_action",
    "resolve_effective_actor_policy",
]
