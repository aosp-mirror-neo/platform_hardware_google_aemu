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
"""Enforcement guardrails for `ProdGitService.run_git` (`:emu_core`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import threading
from typing import Final

from core.actor_policy import (
    ActorPolicy,
    ERROR_CODE_GIT_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
    PrePushHook,
    resolve_actor_policy,
)
from core.errors import AuthError, ExecutionError
from core.git_argv import (
    COMMIT_ALL_LONG_FLAGS,
    COMMIT_SHORT_OPTIONAL_CHARS,
    COMMIT_SHORT_VALUE_CHARS,
    COMMIT_VALUE_LONG_FLAGS,
    CONFIG_QUERY_LONG_FLAGS,
    CONFIG_VALUE_LONG_FLAGS,
    DEFAULT_PUSH_OPTION_POLICY,
    ParsedGitInvocation,
    PushOptionPolicy,
    parse_git_argv,
    resolve_long_flag_prefix,
)
from core.git_argv_config import consume_short_opt_value
from core.git_guard_shared import (
    EMAIL_ENV_KEYS as EMAIL_ENV_KEYS,
    collect_env_role_email_hits as collect_env_role_email_hits,
    extract_git_env_subset as extract_git_env_subset,
    invoke_pre_push_hook as invoke_pre_push_hook,
    is_identity_email_key as is_identity_email_key,
    is_role_agent_email_value as is_role_agent_email_value,
    raise_if_role_agent_email_blocked as raise_if_role_agent_email_blocked,
)

_CONFIG_NON_WRITE_FLAGS: Final[
    frozenset[str]] = CONFIG_QUERY_LONG_FLAGS | frozenset({
        "--unset", "--unset-all", "--rename-section", "--remove-section",
        "--edit", "-e", "-l"
    })
_CONFIG_NON_WRITE_SUBCMDS: Final[frozenset[str]] = frozenset(
    {"edit", "get", "list", "remove-section", "rename-section", "unset"})
_CONFIG_EXTRA_VALUE_LONG_FLAGS: Final[frozenset[str]] = (
    CONFIG_VALUE_LONG_FLAGS | frozenset({"--comment", "--value"}))


def _subcommand_tokens(args: Sequence[str],
                       parsed: ParsedGitInvocation) -> list[str]:
    """Slices post-subcommand argv using the index resolved by `git_argv`."""
    start = parsed.subcommand_args_index
    if start is None or start < 0:
        return []
    return [str(a) for a in args[start:]]


def _find_commit_author_values(tokens: Sequence[str]) -> list[str]:
    """Extracts `--author` values including abbreviated `parse-options` prefixes."""
    found: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            break
        if tok.startswith("--"):
            head = tok.split("=", 1)[0]
            has_eq = "=" in tok
            resolved = resolve_long_flag_prefix(head, COMMIT_ALL_LONG_FLAGS)
            if resolved == "--author":
                if has_eq:
                    found.append(tok.split("=", 1)[1])
                elif idx + 1 < len(tokens):
                    found.append(tokens[idx + 1])
                    idx += 1
            elif resolved in COMMIT_VALUE_LONG_FLAGS and not has_eq:
                if idx + 1 < len(tokens):
                    idx += 1
            idx += 1
            continue
        if tok.startswith("-") and tok != "-":
            chars, step = tok[1:], 1
            for pos, ch in enumerate(chars):
                if ch in COMMIT_SHORT_VALUE_CHARS:
                    _, step = consume_short_opt_value(chars, pos, tokens, idx)
                    break
                if ch in COMMIT_SHORT_OPTIONAL_CHARS:
                    break
            idx += step
            continue
        idx += 1
    return found


def _extract_config_write_kv(tokens: Sequence[str]) -> tuple[str, str] | None:
    """Returns `(key, value)` for a mutating `git config` call, or `None`."""
    pos: list[str] = []
    after_dd = False
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if after_dd or not tok.startswith("-") or tok == "-":
            pos.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_dd = True
            idx += 1
            continue
        if tok.startswith("--"):
            head = tok.split("=", 1)[0]
            if head in _CONFIG_NON_WRITE_FLAGS:
                return None
            if head in _CONFIG_EXTRA_VALUE_LONG_FLAGS and "=" not in tok:
                idx += 2
                continue
            idx += 1
            continue
        if tok in _CONFIG_NON_WRITE_FLAGS:
            return None
        chars, step = tok[1:], 1
        for ch_idx, ch in enumerate(chars):
            if ch in ("l", "e"):
                return None
            if ch == "f":
                _, step = consume_short_opt_value(chars, ch_idx, tokens, idx)
                break
        idx += step
    if not pos:
        return None
    head_sub = pos[0].strip().lower()
    if head_sub in _CONFIG_NON_WRITE_SUBCMDS:
        return None
    if head_sub == "set":
        pos = pos[1:]
    if len(pos) < 2:
        return None
    return pos[0], pos[1]


def _collect_role_agent_email_overrides(
    args: Sequence[str],
    parsed: ParsedGitInvocation,
    effective_env: Mapping[str, str],
) -> list[tuple[str, str]]:
    """Collects any role-agent email values supplied via config, env, or args."""
    hits = collect_env_role_email_hits(parsed.config_entries, effective_env)
    if (parsed.user_email_override is not None and
            is_role_agent_email_value(parsed.user_email_override) and
            not any(src == "user.email" and val == parsed.user_email_override
                    for src, val in hits)):
        hits.append(("user.email", parsed.user_email_override))
    subcmd = parsed.subcommand.lower()
    sub_tokens = _subcommand_tokens(args, parsed)
    if subcmd == "config" and not parsed.is_help_or_query:
        kv = _extract_config_write_kv(sub_tokens)
        if kv is not None:
            canon = is_identity_email_key(kv[0])
            if canon is not None and is_role_agent_email_value(kv[1]):
                hits.append((f"git config {canon}", kv[1]))
    elif subcmd == "commit" and not parsed.is_help_or_query:
        for val in _find_commit_author_values(sub_tokens):
            if is_role_agent_email_value(val):
                hits.append(("git commit --author", val))
    return hits


def build_gerrit_push_args(
        remote: str,
        ref: str,
        target_branch: str,
        *,
        topic: str | None = None,
        notify: str = "OWNER",
        presubmit_ready: bool = False,
        extra_options: Sequence[str] = (),
) -> list[str]:
    """Constructs `git push` argv for `refs/for/<target_branch>`."""
    cmd = ["push", remote, f"{ref}:refs/for/{target_branch}"]
    options: list[str] = []
    if notify:
        options.append(f"notify={notify}")
    options.append("nokeycheck")
    if topic:
        options.append(f"topic={topic}")
    if presubmit_ready:
        options.append("l=Presubmit-Ready+1")
    for opt in extra_options:
        if opt and opt not in options:
            options.append(opt)
    for opt in options:
        cmd.extend(["-o", opt])
    return cmd


def enforce_git_invocation_policy(
    args: Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    actor_policy: ActorPolicy | None = None,
    pre_push_hook: PrePushHook | None = None,
    push_option_policy: PushOptionPolicy | None = None,
    hook_state: threading.local | None = None,
) -> ParsedGitInvocation:
    """Validates a `git` invocation against `parse_git_argv` & `ActorPolicy`.

    Blocks prohibited remote plumbing (`send-pack`, `http-push`, `receive-pack`,
    `daemon`), unsafe config/env overrides (including `--receive-pack` and
    `--exec` plus ambient `os.environ` `GIT_*` overrides when `env is None`),
    role-agent email spoofing (`-c user.email`, `GIT_CONFIG_*`,
    `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_EMAIL`, `EMAIL`, `git config user.email`,
    `git commit --author`) under restricted actors, prohibited push modes, and
    disallowed Gerrit push options. Invokes `pre_push_hook` at most once for
    non-dry-run pushes.
    """
    git_env, effective_env = extract_git_env_subset(env)
    parsed = parse_git_argv(
        args,
        command_cwd=str(cwd) if cwd is not None else ".",
        env_overrides=git_env or None,
    )
    if parsed.is_prohibited_remote_plumbing:
        raise ExecutionError(
            f"Blocked prohibited Git remote plumbing subcommand "
            f"{parsed.subcommand!r} for {parsed.repo_identity_path!r}.",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Use standard 'git push <remote> <src>:refs/for/<branch>' "
                "instead of direct wire-protocol plumbing commands."),
            details={
                "subcommand": parsed.subcommand,
                "repo_identity_path": parsed.repo_identity_path,
            },
        )
    if parsed.has_unsafe_config_override:
        detail = "; ".join(parsed.unsafe_config_reasons)
        raise ExecutionError(
            f"Blocked unsafe Git configuration or command override: {detail}",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Remove non-allowlisted '-c' entries, unsafe GIT_* environment "
                "overrides, '--config-env', '--exec-path=', '--receive-pack', "
                "and '--exec'."),
            details={
                "subcommand": parsed.subcommand,
                "repo_identity_path": parsed.repo_identity_path,
                "reasons": list(parsed.unsafe_config_reasons),
            },
        )

    is_push = (parsed.subcommand.lower() == "push" and
               not parsed.is_help_or_query)
    role_email_hits = _collect_role_agent_email_overrides(
        args, parsed, effective_env)
    if not is_push and not role_email_hits:
        return parsed

    effective_policy = (actor_policy
                        if actor_policy is not None else resolve_actor_policy())

    raise_if_role_agent_email_blocked(role_email_hits, effective_policy)

    if not is_push:
        return parsed

    if parsed.has_prohibited_push_mode:
        detail = "; ".join(parsed.prohibited_push_reasons)
        raise ExecutionError(
            f"Blocked prohibited 'git push' invocation for "
            f"{parsed.repo_identity_path!r}: {detail}",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Push explicit '<src>:refs/for/<branch>' refspecs without "
                "deletions, negative refspecs, wildcards, or '--all'/'--mirror'."
            ),
            details={
                "repo_identity_path": parsed.repo_identity_path,
                "reasons": list(parsed.prohibited_push_reasons),
            },
        )

    opt_policy = push_option_policy or DEFAULT_PUSH_OPTION_POLICY
    decision = opt_policy.evaluate_invocation(parsed, effective_policy)
    if not decision.allowed:
        detail = "; ".join(decision.reasons)
        raise AuthError(
            f"Blocked disallowed Gerrit push option(s) under actor policy "
            f"{effective_policy.actor_kind.value!r}: {detail}",
            error_code=ERROR_CODE_PUSH_OPTION_DENIED,
            remediation=(
                "Remove blocked push options (such as 'submit', 'm=', "
                "'publish-comments', 'ready', 'attention=', 'notify=ALL', or "
                "restricted labels) before pushing."),
            details={
                "rejected_options": list(decision.rejected_options),
                "reasons": list(decision.reasons),
                "actor_kind": effective_policy.actor_kind.value,
                "can_mutate_remote": effective_policy.can_mutate_remote,
                "repo_identity_path": parsed.repo_identity_path,
            },
        )

    if pre_push_hook is not None and not parsed.is_dry_run:
        invoke_pre_push_hook(
            pre_push_hook,
            parsed,
            effective_policy,
            cwd=cwd,
            hook_state=hook_state,
            op_label="git push",
        )
    return parsed
