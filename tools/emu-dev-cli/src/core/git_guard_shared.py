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
"""Shared env/email/hook guard helpers for git and `repo upload` policies."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import re
import threading
from typing import Final

from core.actor_policy import (
    ActorPolicy,
    ERROR_CODE_GIT_POLICY_DENIED,
    ERROR_CODE_POLICY_DENIED,
    PrePushHook,
    ROLE_AGENT_PREFIXES,
    is_role_agent_principal,
)
from core.errors import AuthError, ExecutionError
from core.git_argv import ParsedGitInvocation, ParsedRepoInvocation
from core.git_argv_config import normalize_git_config_key

_SAFE_AMBIENT_GIT_EDITORS: Final[frozenset[str]] = frozenset(
    {"", "false", "true", ":"})
EMAIL_ENV_KEYS: Final[frozenset[str]] = frozenset(
    {"EMAIL", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"})
_EMAIL_CONFIG_KEYS: Final[frozenset[str]] = frozenset(
    {"user.email", "author.email", "committer.email"})
_ANGLE_EMAIL_RE: Final[re.Pattern[str]] = re.compile(r"<([^<>]+)>")


def extract_git_env_subset(
    env: Mapping[str, str] | None,) -> tuple[dict[str, str], Mapping[str, str]]:
    """Returns `(git_env_for_parser, effective_env)` filtering to `GIT_*` keys.

    Filters out unrelated keys (e.g., `http_proxy` / `HTTP_PROXY`) so case-fold
    collision checks run solely on `GIT_*` variables while still catching
    duplicates like `git_dir` / `GIT_DIR`. When `env is None`, inspects the
    ambient `os.environ` `GIT_*` slice and permits a single non-duplicate
    non-executing `GIT_EDITOR` sentinel (`""`, `"false"`, `"true"`, `":"`).
    """
    is_ambient = env is None
    effective: Mapping[str, str] = os.environ if is_ambient else env
    git_env: dict[str, str] = {}
    editor_keys: list[str] = []
    for raw_k, raw_v in effective.items():
        key = str(raw_k)
        up = key.upper()
        if not up.startswith("GIT_"):
            continue
        val = str(raw_v)
        git_env[key] = val
        if up == "GIT_EDITOR":
            editor_keys.append(key)
    if (is_ambient and len(editor_keys) == 1 and
            git_env[editor_keys[0]].strip() in _SAFE_AMBIENT_GIT_EDITORS):
        del git_env[editor_keys[0]]
    return git_env, effective


def _matches_role_prefix(token: str) -> bool:
    cleaned = token.strip().strip("\"'<>").strip()
    if not cleaned:
        return False
    local = cleaned.split("@", 1)[0].strip().strip("\"'<>").strip().lower()
    return local.startswith(ROLE_AGENT_PREFIXES)


def is_role_agent_email_value(raw: str | None) -> bool:
    """Returns True if `raw` matches a role-agent identity prefix.

    Checks bare, `+`-tagged, angle-bracketed (`Name <addr>`), quoted, and
    overlong email strings without rejecting `>128`-char local parts.
    """
    if not raw:
        return False
    text = str(raw).strip()
    if not text:
        return False
    if _matches_role_prefix(text):
        return True
    for inner in _ANGLE_EMAIL_RE.findall(text):
        if _matches_role_prefix(inner):
            return True
    if "<" in text and _matches_role_prefix(text.split("<", 1)[1]):
        return True
    return is_role_agent_principal(text)


def is_identity_email_key(raw_key: str) -> str | None:
    """Returns canonical identity email key (`user|author|committer.email`)."""
    norm = normalize_git_config_key(raw_key)
    if norm is None or norm[1]:
        return None
    canon = f"{norm[0]}.{norm[2]}"
    return canon if canon in _EMAIL_CONFIG_KEYS else None


def collect_env_role_email_hits(
    config_entries: Sequence[tuple[str, str | None]],
    effective_env: Mapping[str, str],
) -> list[tuple[str, str]]:
    """Collects role-agent email values from config entries and env vars."""
    hits: list[tuple[str, str]] = []
    for raw_key, raw_val in config_entries:
        canon = is_identity_email_key(raw_key)
        if (canon is not None and raw_val is not None and
                is_role_agent_email_value(raw_val)):
            hits.append((canon, raw_val))
    for raw_k, raw_v in effective_env.items():
        up = str(raw_k).upper()
        if up in EMAIL_ENV_KEYS:
            val = str(raw_v)
            if is_role_agent_email_value(val):
                hits.append((up, val))
    return hits


def raise_if_role_agent_email_blocked(
    role_email_hits: Sequence[tuple[str, str]],
    effective_policy: ActorPolicy,
) -> None:
    """Raises `AuthError` if a restricted actor sets a role-agent email."""
    if not role_email_hits or effective_policy.can_mutate_remote:
        return
    src, bad_email = role_email_hits[0]
    raise AuthError(
        f"Blocked role-agent {src} override {bad_email!r} under restricted "
        f"actor policy {effective_policy.actor_kind.value!r}.",
        error_code=ERROR_CODE_POLICY_DENIED,
        remediation=(
            "Use your own human email instead of a role-agent identity."),
        details={
            "email_source": src,
            "user_email_override": bad_email,
            "blocked_overrides": [f"{s}={v}" for s, v in role_email_hits],
            "actor_kind": effective_policy.actor_kind.value,
        },
    )


def invoke_pre_push_hook(
    hook: PrePushHook,
    parsed: ParsedGitInvocation | ParsedRepoInvocation,
    policy: ActorPolicy,
    *,
    cwd: Path | str | None,
    hook_state: threading.local | None,
    op_label: str,
) -> None:
    """Runs `pre_push_hook` once while blocking re-entrant pushes/uploads."""
    if hook_state is None:
        hook(parsed, policy, cwd=cwd)
        return
    if getattr(hook_state, "in_push_hook", False):
        raise ExecutionError(
            f"Re-entrant {op_label!r} inside pre_push_hook is blocked.",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Hooks may inspect git state, not trigger pushes or uploads."),
        )
    hook_state.in_push_hook = True
    try:
        hook(parsed, policy, cwd=cwd)
    finally:
        hook_state.in_push_hook = False
