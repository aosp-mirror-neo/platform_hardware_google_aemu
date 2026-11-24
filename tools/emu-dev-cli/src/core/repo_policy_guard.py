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
"""Enforcement guardrails and record type for `GitService.run_repo_upload`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
import threading
from types import MappingProxyType
from typing import Final

from core.actor_policy import (
    ActorPolicy,
    ERROR_CODE_GIT_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
    PrePushHook,
    resolve_actor_policy,
)
from core.errors import AuthError, ExecutionError, UsageError
from core.git_argv import (
    DEFAULT_PUSH_OPTION_POLICY,
    ParsedRepoInvocation,
    PushOptionPolicy,
    parse_repo_argv,
)
from core.git_argv_config import normalize_git_config_key, parse_git_config_env
from core.git_guard_shared import (
    collect_env_role_email_hits,
    extract_git_env_subset,
    invoke_pre_push_hook,
    raise_if_role_agent_email_blocked,
)

DEFAULT_REPO_UPLOAD_TIMEOUT_SEC: Final[float] = 300.0


@dataclass(frozen=True)
class RepoUploadCall:
    """Immutable record of a `FakeGitService.run_repo_upload` invocation."""

    repo_dir: Path
    args: tuple[str, ...]
    actor_policy: ActorPolicy | None = None
    check: bool = False
    timeout_sec: float | None = DEFAULT_REPO_UPLOAD_TIMEOUT_SEC
    env: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "repo_dir", Path(self.repo_dir))
        object.__setattr__(self, "args", tuple(str(a) for a in self.args))
        if self.env is not None:
            frozen = MappingProxyType({
                str(k): str(v) for k, v in self.env.items()
            })
            object.__setattr__(self, "env", frozen)

    @property
    def command(self) -> tuple[str, ...]:
        """Returns the full `('repo', *args)` argv tuple."""
        return ("repo", *self.args)


def resolve_repo_actor_policy(
    bound_policy: ActorPolicy | None,
    override_policy: ActorPolicy | None,
) -> ActorPolicy:
    """Resolves the effective `ActorPolicy` with monotonic narrowing.

    When `bound_policy` is already attached to `ProdGitService`, a per-call
    `override_policy` may only restrict authority further (never relax
    `can_mutate_remote` from `False` to `True` or downgrade `state_gate_mode`
    from `ENFORCE` to `ADVISORY`).
    """
    if override_policy is not None and not isinstance(override_policy,
                                                      ActorPolicy):
        raise TypeError(
            "actor_policy must be an ActorPolicy instance or None, got "
            f"{type(override_policy).__name__}.")
    if bound_policy is None:
        return (override_policy
                if override_policy is not None else resolve_actor_policy())
    if override_policy is None or override_policy is bound_policy:
        return bound_policy
    should_disable = (
        override_policy.remote_mutation_disabled
        or (bound_policy.can_mutate_remote
            and not override_policy.can_mutate_remote)
        or (bound_policy.can_review_gerrit
            and not override_policy.can_review_gerrit)
    )
    return bound_policy.with_overrides(
        disable_remote_mutation=should_disable,
        enforce_formal_state_gate=override_policy.is_enforce,
        reason="Monotonic narrowing from per-call repo upload actor_policy.",
    )


def _extract_env_push_options(
    config_entries: Sequence[tuple[str, str | None]],) -> tuple[str, ...]:
    """Extracts `push.pushoption` values injected via `GIT_CONFIG_*` env."""
    opts: list[str] = []
    for raw_key, raw_val in config_entries:
        if not raw_val:
            continue
        norm = normalize_git_config_key(raw_key)
        if norm is not None and not norm[
                1] and f"{norm[0]}.{norm[2]}" == "push.pushoption":
            opts.append(str(raw_val))
    return tuple(opts)


def _merge_rejected_tokens(
    primary: Sequence[str],
    secondary: Sequence[str],
) -> list[str]:
    merged = list(primary)
    for item in secondary:
        if item not in merged:
            merged.append(item)
    return merged


def _collect_delimiter_smuggling_errors(
    parsed: ParsedRepoInvocation,) -> tuple[list[str], list[str]]:
    """Checks `--pd` and `--label` operands for Gerrit `,` / `%` delimiters."""
    bad_tokens: list[str] = []
    reasons: list[str] = []
    if parsed.patchset_description is not None and (
            "," in parsed.patchset_description or
            "%" in parsed.patchset_description):
        bad_tokens.append(f"--pd={parsed.patchset_description}")
        reasons.append(
            f"Disallowed magic delimiter in '--pd={parsed.patchset_description}'; "
            "remove ',' and '%' characters.")
    for label in parsed.labels:
        if "%" in label or "," in label:
            bad_tokens.append(f"label={label}")
            reasons.append(f"Disallowed delimiter in '--label={label}'; "
                           "remove Gerrit refspec suffixes.")
    return bad_tokens, reasons


def enforce_repo_upload_policy(
    args: Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    bound_actor_policy: ActorPolicy | None = None,
    actor_policy: ActorPolicy | None = None,
    pre_push_hook: PrePushHook | None = None,
    push_option_policy: PushOptionPolicy | None = None,
    hook_state: threading.local | None = None,
) -> ParsedRepoInvocation:
    """Validates a `repo upload` invocation against `parse_repo_argv` and policy.

    Rejects unsafe `GIT_*` environment overrides (including `GIT_DIR` /
    `GIT_WORK_TREE` redirection), non-`upload` subcommands, unrecognized
    flags/aliases, delimiter smuggling (`--topic`, `--dest`, `--re`, `--cc`,
    `--hashtag`, `--pd`, `--label`), role-agent email spoofing under restricted
    actors, disallowed Gerrit push options/labels (including `GIT_CONFIG_*`
    `push.pushoption` injection), and re-entrant pushes inside `pre_push_hook`.
    """
    if isinstance(args, (str, bytes)):
        raise TypeError(
            "args must be a sequence of argv tokens, not a bare str/bytes.")
    if cwd is not None and not str(cwd).strip():
        raise UsageError(
            "repo_dir must be a non-empty directory path.",
            remediation=
            "Pass a valid repository directory path (e.g. Path('.')).",
        )
    git_env, effective_env = extract_git_env_subset(env)
    env_cfg = parse_git_config_env(git_env or None)
    cwd_str = str(cwd) if cwd is not None else "."
    if env_cfg.has_unsafe:
        detail = "; ".join(env_cfg.unsafe_reasons)
        raise ExecutionError(
            f"Blocked unsafe Git environment override during 'repo upload': "
            f"{detail}",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Remove unsafe GIT_* environment overrides or non-allowlisted "
                "GIT_CONFIG_* entries before running 'repo upload'."),
            details={
                "cwd": cwd_str,
                "reasons": list(env_cfg.unsafe_reasons),
            },
        )
    if env_cfg.git_dir is not None or env_cfg.work_tree is not None:
        blocked_vars = [
            key for key, val in (("GIT_DIR", env_cfg.git_dir),
                                 ("GIT_WORK_TREE", env_cfg.work_tree))
            if val is not None
        ]
        raise ExecutionError(
            "Blocked unsupported Git repository redirection env override(s) "
            f"during 'repo upload': {', '.join(blocked_vars)}.",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=("Unset GIT_DIR and GIT_WORK_TREE and pass the target "
                         "repository via repo_dir instead."),
            details={
                "cwd": cwd_str,
                "blocked_env_vars": blocked_vars,
            },
        )

    parsed = parse_repo_argv(args, command_cwd=cwd_str)
    if parsed.subcommand != "upload":
        detail = ("; ".join(parsed.unknown_reasons)
                  if parsed.unknown_reasons else
                  f"expected subcommand 'upload', got {parsed.subcommand!r}")
        raise ExecutionError(
            f"Blocked non-upload 'repo' invocation in {cwd_str!r}: {detail}.",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Pass 'upload' arguments (e.g. ['upload', '.', '--cbr', '-y']) "
                "to run_repo_upload()."),
            details={
                "subcommand": parsed.subcommand,
                "cwd": cwd_str,
                "unknown_tokens": list(parsed.unknown_tokens),
                "reasons": list(parsed.unknown_reasons),
            },
        )

    smuggle_toks, smuggle_reasons = _collect_delimiter_smuggling_errors(parsed)
    if parsed.has_unknown_flag_or_alias or smuggle_toks:
        unknown_tokens = [*parsed.unknown_tokens, *smuggle_toks]
        reasons = [*parsed.unknown_reasons, *smuggle_reasons]
        detail = "; ".join(reasons)
        raise ExecutionError(
            f"Blocked unrecognized or malformed 'repo upload' option(s) in "
            f"{cwd_str!r}: {detail}",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Remove unknown flags, missing option operands, or Gerrit "
                "delimiter suffixes (',' / '%') before uploading."),
            details={
                "cwd": cwd_str,
                "unknown_tokens": unknown_tokens,
                "reasons": reasons,
            },
        )

    effective_policy = resolve_repo_actor_policy(bound_actor_policy,
                                                 actor_policy)

    role_email_hits = collect_env_role_email_hits(env_cfg.entries,
                                                  effective_env)
    raise_if_role_agent_email_blocked(role_email_hits, effective_policy)

    opt_policy = push_option_policy or DEFAULT_PUSH_OPTION_POLICY
    decision = opt_policy.evaluate_invocation(parsed, effective_policy)
    env_push_opts = _extract_env_push_options(env_cfg.entries)
    env_decision = (opt_policy.evaluate(
        env_push_opts, can_mutate_remote=effective_policy.can_mutate_remote)
                    if env_push_opts else None)
    if not decision.allowed or (env_decision is not None and
                                not env_decision.allowed):
        rejected = _merge_rejected_tokens(
            decision.rejected_options,
            env_decision.rejected_options if env_decision is not None else (),
        )
        reasons = _merge_rejected_tokens(
            decision.reasons,
            env_decision.reasons if env_decision is not None else (),
        )
        raise AuthError(
            f"Blocked disallowed 'repo upload' push option(s) under actor "
            f"policy {effective_policy.actor_kind.value!r}: "
            f"{'; '.join(reasons)}",
            error_code=ERROR_CODE_PUSH_OPTION_DENIED,
            remediation=(
                "Remove blocked upload options (such as '--ready', '--pd', "
                "'submit', 'publish-comments', 'attention=', 'notify=ALL', or "
                "restricted '--label' votes) before uploading."),
            details={
                "rejected_options": rejected,
                "reasons": reasons,
                "actor_kind": effective_policy.actor_kind.value,
                "can_mutate_remote": effective_policy.can_mutate_remote,
                "cwd": cwd_str,
            },
        )

    if (pre_push_hook is not None and not parsed.is_dry_run and
            not parsed.is_help_or_query):
        invoke_pre_push_hook(
            pre_push_hook,
            parsed,
            effective_policy,
            cwd=cwd,
            hook_state=hook_state,
            op_label="repo upload",
        )
    return parsed
