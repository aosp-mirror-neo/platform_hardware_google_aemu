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
"""Fail-closed `ActorPolicy` resolution and bypass validation (`:emu_core`).

Internal helper module; callers should import via `core.actor_policy`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from types import MappingProxyType
from typing import Any, Final, Literal

from core.actor_credentials import (
    CredentialEvidence,
    CredentialProbeRoots,
    probe_credentials,
)
from core.actor_principal import (
    HostUidClassification,
    PrincipalResolution,
    UidLookup,
    UidProvider,
    is_engineering_agent_principal,
    resolve_host_principal,
)
from core.errors import ExecutionError, UsageError

ENV_ENFORCE_FORMAL_STATE_GATE: Final[str] = "AEMU_ENFORCE_FORMAL_STATE_GATE"
ENV_DISABLE_REMOTE_MUTATION: Final[str] = "AEMU_DISABLE_REMOTE_MUTATION"
ENV_SKIP_REVIEW_SWARM: Final[str] = "AEMU_SKIP_REVIEW_SWARM"
ENV_ALLOW_REVIEW_FINDINGS: Final[str] = "AEMU_ALLOW_REVIEW_FINDINGS"
ENV_STAGE0_ONLY_MAX_CODE_LINES: Final[str] = "AEMU_STAGE0_ONLY_MAX_CODE_LINES"

ERROR_CODE_POLICY_DENIED: Final[str] = "ACTOR_POLICY_DENIED"
ERROR_CODE_GATE_BYPASS_BLOCKED: Final[str] = "FORMAL_GATE_BYPASS_BLOCKED"
ERROR_CODE_GIT_POLICY_DENIED: Final[str] = "GIT_POLICY_DENIED"
ERROR_CODE_PUSH_OPTION_DENIED: Final[str] = "PUSH_OPTION_DENIED"

REVIEW_VERDICT_GERRIT_FILENAME: Final[Literal["gerrit_review_payload.json"]] = (
    "gerrit_review_payload.json"
)
REVIEW_VERDICT_LOCAL_FILENAME: Final[Literal["local_review_verdict.json"]] = (
    "local_review_verdict.json"
)


def review_verdict_filename_for_actor(
    can_mutate_remote: bool,
) -> Literal["local_review_verdict.json", "gerrit_review_payload.json"]:
    """Returns review verdict filename keyed on `can_mutate_remote`."""
    return (
        REVIEW_VERDICT_GERRIT_FILENAME
        if can_mutate_remote
        else REVIEW_VERDICT_LOCAL_FILENAME
    )


def address_review_workflow_for_actor(
    can_review_gerrit: bool,
) -> Literal["address-review", "address-review-local"]:
    """Returns `address-review*` workflow name keyed on `can_review_gerrit`."""
    return "address-review" if can_review_gerrit else "address-review-local"


def find_blocked_gate_bypasses(
    policy: Any,
    *,
    env: Mapping[str, str] | None = None,
    skip_review_swarm: bool = False,
    cli_args: Sequence[str] = (),
) -> tuple[str, ...]:
    """Lists active bypass env vars/flags prohibited under `ENFORCE`."""
    return evaluate_bypass_list(
        policy.state_gate_mode.value,
        env=env,
        skip_review_swarm=skip_review_swarm,
        cli_args=cli_args,
    )


def validate_no_gate_bypass(
    policy: Any,
    *,
    env: Mapping[str, str] | None = None,
    skip_review_swarm: bool = False,
    cli_args: Sequence[str] = (),
) -> None:
    """Raises `ExecutionError` if any bypass is active under `ENFORCE`."""
    blocked = find_blocked_gate_bypasses(
        policy,
        env=env,
        skip_review_swarm=skip_review_swarm,
        cli_args=cli_args,
    )
    raise_if_bypasses_active(
        policy.actor_kind.value,
        policy.state_gate_mode.value,
        blocked,
    )

TRUTHY_ENV_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
FALSY_ENV_VALUES: Final[frozenset[str]] = frozenset(
    {"", "0", "false", "no", "off"})


def is_env_flag_enabled(env: Mapping[str, str], name: str) -> bool:
    """Returns True when `env[name]` is a canonical truthy toggle string."""
    return str(env.get(name) or "").strip().lower() in TRUTHY_ENV_VALUES


def _is_env_bypass_active(env: Mapping[str, str], name: str) -> str | None:
    if name not in env:
        return None
    raw = str(env.get(name) or "").strip()
    return None if raw.lower() in FALSY_ENV_VALUES else raw


def _check_skip_review_swarm_flag(cli_args: Sequence[str]) -> str | None:
    for arg in cli_args:
        tok = str(arg).strip()
        if tok == "--skip-review-swarm":
            return "--skip-review-swarm"
        if tok.startswith("--skip-review-swarm="):
            val = tok.split("=", 1)[1].strip().lower()
            if val not in FALSY_ENV_VALUES:
                return tok
    return None


def classify_role_actor_value(username: str) -> str:
    """Returns the canonical `ActorKind` value for a role-agent username."""
    if username.startswith("groupagent-"):
        return "group_agent"
    if username.startswith("corpagent-eng-"):
        return "corp_agent_eng"
    return "corp_agent_other"


def evaluate_bypass_list(
        state_gate_mode_value: str,
        *,
        env: Mapping[str, str] | None = None,
        skip_review_swarm: bool = False,
        cli_args: Sequence[str] = (),
) -> tuple[str, ...]:
    """Lists active bypass flags/env vars when `state_gate_mode == ENFORCE`."""
    if state_gate_mode_value != "ENFORCE":
        return ()
    active_env = os.environ if env is None else env
    blocked: list[str] = []
    if skip_review_swarm:
        blocked.append("--skip-review-swarm")
    else:
        cli_hit = _check_skip_review_swarm_flag(cli_args)
        if cli_hit is not None:
            blocked.append(cli_hit)
    skip_val = _is_env_bypass_active(active_env, ENV_SKIP_REVIEW_SWARM)
    if skip_val is not None:
        blocked.append(f"{ENV_SKIP_REVIEW_SWARM}={skip_val}")
    allow_val = _is_env_bypass_active(active_env, ENV_ALLOW_REVIEW_FINDINGS)
    if allow_val is not None:
        blocked.append(f"{ENV_ALLOW_REVIEW_FINDINGS}={allow_val}")
    if ENV_STAGE0_ONLY_MAX_CODE_LINES in active_env:
        cap = str(active_env.get(ENV_STAGE0_ONLY_MAX_CODE_LINES) or "").strip()
        if cap:
            blocked.append(f"{ENV_STAGE0_ONLY_MAX_CODE_LINES}={cap}")
    return tuple(blocked)


def raise_if_bypasses_active(
    actor_kind_value: str,
    state_gate_mode_value: str,
    blocked: Sequence[str],
) -> None:
    """Raises `ExecutionError` describing active blocked gate bypasses."""
    if not blocked:
        return
    raise ExecutionError(
        "Blocked review-gate bypass(es) under ENFORCE state gate mode: "
        f"{', '.join(blocked)}.",
        error_code=ERROR_CODE_GATE_BYPASS_BLOCKED,
        remediation=(
            "Unset AEMU_SKIP_REVIEW_SWARM, AEMU_ALLOW_REVIEW_FINDINGS, and "
            "AEMU_STAGE0_ONLY_MAX_CODE_LINES, and omit --skip-review-swarm."),
        details={
            "blocked_bypasses": list(blocked),
            "actor_kind": actor_kind_value,
            "state_gate_mode": state_gate_mode_value,
        },
    )


def evaluate_role_agent_lattice(
    principal: PrincipalResolution,
    evidence: CredentialEvidence,
) -> tuple[str, bool, str, tuple[str, ...]]:
    """Computes `(kind_value, can_mutate, gate_mode_value, reasons)`."""
    username = principal.kernel_username or ""
    kind_val = classify_role_actor_value(username)
    reasons = [principal.reason]
    if is_engineering_agent_principal(username):
        mode_val = "ENFORCE"
        reasons.append(
            f"State gate locked to ENFORCE for engineering agent {username!r}.")
    elif evidence.eng_role_principals:
        mode_val = "ENFORCE"
        reasons.append(
            "State gate locked to ENFORCE due to active engineering role "
            "credentials.")
    else:
        mode_val = "ADVISORY"
        reasons.append(
            f"Non-engineering role account {username!r} defaults to ADVISORY.")

    has_own_cred = evidence.has_active_role_cred(username)
    lfa_mismatch = (evidence.lfa_role_principal is not None and
                    evidence.lfa_role_principal != username)
    if (has_own_cred and not evidence.has_any_active_human_cred and
            not lfa_mismatch):
        can_mutate = True
        reasons.append(
            f"Active role credentials verified for {username!r} with zero "
            "human credential presence.")
    else:
        can_mutate = False
        if not has_own_cred:
            reasons.append(f"No active credential found matching {username!r}; "
                           "failing closed with can_mutate_remote=False.")
        if evidence.has_any_active_human_cred:
            reasons.append(
                "Co-present human credential detected; failing closed with "
                "can_mutate_remote=False.")
        if lfa_mismatch:
            reasons.append(
                f"Capsule LFA role {evidence.lfa_role_principal!r} conflicts "
                f"with kernel user {username!r}; failing closed.")
    return (kind_val, can_mutate, mode_val, tuple(reasons))


def evaluate_ambiguous_lattice(
    principal: PrincipalResolution,
    evidence: CredentialEvidence,
) -> tuple[str, bool, str, tuple[str, ...]]:
    """Computes fail-closed lattice position for `PRIVILEGED_OR_AMBIGUOUS`."""
    reasons = [principal.reason]
    mode_val = "ADVISORY"
    if is_engineering_agent_principal(principal.kernel_username):
        mode_val = "ENFORCE"
        reasons.append(
            f"Locked to ENFORCE because kernel user "
            f"{principal.kernel_username!r} matches engineering role prefix.")
    elif is_engineering_agent_principal(principal.sudo_username):
        mode_val = "ENFORCE"
        reasons.append(
            "Locked to ENFORCE because SUDO_UID resolves to engineering role "
            f"{principal.sudo_username!r}.")
    elif evidence.eng_role_principals:
        mode_val = "ENFORCE"
        names = ", ".join(sorted(evidence.eng_role_principals))
        reasons.append(
            "Locked to ENFORCE because active engineering role credential(s) "
            f"are present: {names}.")
    elif (principal.sudo_uid is not None and
          (principal.sudo_uid_malformed or principal.sudo_username is None) and
          evidence.role_principals):
        mode_val = "ENFORCE"
        reasons.append(
            "Locked to ENFORCE due to malformed or unmapped SUDO_UID alongside "
            "active role credential(s).")
    reasons.append("Ambiguous or privileged host identity fails closed with "
                   "can_mutate_remote=False.")
    return ("ambiguous", False, mode_val, tuple(reasons))


def compute_actor_lattice_inputs(
    *,
    env: Mapping[str, str] | None = None,
    uid_provider: UidProvider | None = None,
    uid_lookup: UidLookup | None = None,
    probe_roots: CredentialProbeRoots | None = None,
) -> tuple[PrincipalResolution, CredentialEvidence, str, bool, str, tuple[str,
                                                                          ...]]:
    """Resolves host principal, credential evidence, and base lattice values."""
    active_env = os.environ if env is None else env
    principal = resolve_host_principal(
        env=active_env,
        uid_provider=uid_provider,
        uid_lookup=uid_lookup,
    )
    evidence = probe_credentials(roots=probe_roots, env=active_env)
    cls = principal.classification
    if cls == HostUidClassification.VERIFIED_UNPRIVILEGED_HUMAN:
        return (
            principal,
            evidence,
            "human_interactive",
            False,
            "ADVISORY",
            (
                principal.reason,
                "Verified unprivileged human UID takes ADVISORY precedence "
                "with can_mutate_remote=False.",
            ),
        )
    if cls == HostUidClassification.VERIFIED_ROLE_AGENT:
        kind_v, mut, mode_v, reasons = evaluate_role_agent_lattice(
            principal, evidence)
        return (principal, evidence, kind_v, mut, mode_v, reasons)
    kind_v, mut, mode_v, reasons = evaluate_ambiguous_lattice(
        principal, evidence)
    return (principal, evidence, kind_v, mut, mode_v, reasons)


def coerce_state_gate_mode_value(raw: object) -> str:
    """Validates and normalizes `state_gate_mode` to `'ADVISORY'|'ENFORCE'`."""
    upper = str(raw).strip().upper()
    if upper in ("ADVISORY", "ENFORCE"):
        return upper
    raise UsageError(
        f"Invalid state_gate_mode {raw!r}; expected 'ADVISORY' or 'ENFORCE'.",
        remediation="Use StateGateMode.ADVISORY or StateGateMode.ENFORCE.",
    )


def compute_monotonic_override_pair(
    current_mutate: bool,
    current_mode: str,
    *,
    disable_remote_mutation: bool = False,
    enforce_formal_state_gate: bool = False,
    can_mutate_remote: bool | None = None,
    state_gate_mode: object | None = None,
) -> tuple[bool, str]:
    """Computes strictly monotonic `(next_can_mutate, next_mode_value)`."""
    if type(disable_remote_mutation) is not bool:
        raise UsageError(
            "disable_remote_mutation override must be an exact bool, got "
            f"{type(disable_remote_mutation).__name__}.",
            remediation="Pass True or False for disable_remote_mutation.",
        )
    if disable_remote_mutation and can_mutate_remote is True:
        raise UsageError(
            "Conflicting overrides: cannot both disable and enable remote "
            "mutation.")
    next_mutate = current_mutate
    if can_mutate_remote is not None:
        if type(can_mutate_remote) is not bool:
            raise UsageError("can_mutate_remote override must be a bool.")
        if can_mutate_remote and not current_mutate:
            raise UsageError(
                "Cannot relax ActorPolicy remote mutation from False to True.",
                remediation=(
                    "ActorPolicy overrides are strictly monotonic; remote "
                    "mutation requires a verified role-agent session."),
            )
        next_mutate = can_mutate_remote
    if disable_remote_mutation:
        next_mutate = False

    next_mode = current_mode
    if state_gate_mode is not None:
        req = coerce_state_gate_mode_value(
            getattr(state_gate_mode, "value", state_gate_mode))
        if enforce_formal_state_gate and req == "ADVISORY":
            raise UsageError(
                "Conflicting overrides: cannot both enforce and set ADVISORY "
                "state gate mode.")
        if current_mode == "ENFORCE" and req == "ADVISORY":
            raise UsageError(
                "Cannot relax ActorPolicy state_gate_mode from ENFORCE to "
                "ADVISORY.",
                remediation=(
                    "The formal state gate cannot be downgraded once locked "
                    "to ENFORCE."),
            )
        next_mode = req
    if enforce_formal_state_gate:
        next_mode = "ENFORCE"
    return (next_mutate, next_mode)


TEST_POLICY_DEFAULTS: Final[Mapping[str, tuple[
    bool, str, HostUidClassification, int, str]]] = MappingProxyType({
        "human_interactive": (
            False,
            "ADVISORY",
            HostUidClassification.VERIFIED_UNPRIVILEGED_HUMAN,
            1000,
            "testuser",
        ),
        "group_agent": (
            True,
            "ENFORCE",
            HostUidClassification.VERIFIED_ROLE_AGENT,
            2000,
            "groupagent-test",
        ),
        "corp_agent_eng": (
            True,
            "ENFORCE",
            HostUidClassification.VERIFIED_ROLE_AGENT,
            2001,
            "corpagent-eng-test",
        ),
        "corp_agent_other": (
            True,
            "ADVISORY",
            HostUidClassification.VERIFIED_ROLE_AGENT,
            2002,
            "corpagent-lean-test",
        ),
        "autonomous_agent": (
            True,
            "ENFORCE",
            HostUidClassification.VERIFIED_ROLE_AGENT,
            2000,
            "groupagent-test",
        ),
        "ambiguous": (
            False,
            "ADVISORY",
            HostUidClassification.PRIVILEGED_OR_AMBIGUOUS,
            0,
            "root",
        ),
    })
