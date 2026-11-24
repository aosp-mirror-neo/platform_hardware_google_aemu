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
"""CLI subcommand guardrails for `gerrit`, `gerrilla`, `critique`, and Chat."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Final

from commands.harness.command_rewrite import (
    GERRIT_CLI_EXES,
    GERRIT_COMMENTS_PUBLISH_VALUE_FLAGS,
    can_rewrite_gerrit_comments_publish,
    strip_gerrit_leading_flags,
)
from commands.harness.curl_rest_classifier import CURL_GUARD_PREFIX
from commands.harness.curl_rest_method import DYNAMIC_INLINE_RE
from commands.harness.upload_sibling_policy import HELP_FLAGS, is_pure_help_args
from core.actor_policy import ActorPolicy, StateGateMode
from core.shell_segments import ScannedShellSegment

GERRILLA_EXES: Final[frozenset[str]] = frozenset({"gerrilla"})
CRITIQUE_EXES: Final[frozenset[str]] = frozenset(
    {"critique", "gemini-agents-critique"})
CHAT_CLI_EXES: Final[frozenset[str]] = frozenset({
    "chat-cli", "chat_cli", "gchat", "gchat-cli", "gchat_cli",
    "gemini-agents-gchat",
})
_CHAT_READONLY_SUBCMDS: Final[frozenset[str]] = frozenset({
    "get", "help", "list", "read", "readonly", "search", "show", "status",
    "version",
})
_GERRIT_READONLY_SUBCMDS: Final[frozenset[str]] = frozenset({
    "blame", "capabilities", "cat", "change", "changes", "checkout",
    "checks", "checksubmit", "commit-log", "completion", "conversations",
    "diff", "fetch-commit", "file-experts", "files", "get-rationale",
    "gitiles-diff", "help", "info", "list", "related", "resume", "search",
    "status", "stream", "ui", "version", "wait", "watch",
})
_GERRIT_CHILD_VALUE_FLAGS: Final[frozenset[str]] = (
    GERRIT_COMMENTS_PUBLISH_VALUE_FLAGS | frozenset({
        "--category", "--cc", "--commit", "--end", "--end-char", "--end-line",
        "--mdb", "--path", "--payload", "--repo", "--reviewer", "--severity",
        "--start", "--start-char", "--start-line", "--user",
    }))
_UNSAFE_NOTIFY_MSG: Final[str] = (
    f"{CURL_GUARD_PREFIX}: 'gerrit vote' and 'gerrit messages post' "
    "do not support '--notify=OWNER' and trigger GMR Result: 6 "
    "email rejections (b/567559614). Use 'emu-dev-cli gerrit "
    "reply' or 'gob-curl' with '\"notify\": \"OWNER\"' instead."
)
_GERRIT_ENFORCE_BLOCKED_SUBCMDS: Final[frozenset[str]] = frozenset(
    {"abandon", "submit"})
_GERRIT_INTERACTIVE_REVIEW_SUBCMDS: Final[frozenset[str]] = frozenset(
    {"comment", "reply", "resolve", "review", "upload"})
_COMMENTS_MUTATING_ACTIONS: Final[frozenset[str]] = frozenset(
    {"delete", "post", "publish", "reply", "resolve", "update"})
_SIMPLE_GROUP_READONLY_ACTIONS: Final[dict[str, frozenset[str]]] = {
    "attention": frozenset({"list"}),
    "commit-message": frozenset({"", "get"}),
    "findings": frozenset({"", "list", "get"}),
    "labels": frozenset({"", "list"}),
}
_CRITIQUE_BOOL_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--json", "--quiet", "--verbose", "-q", "-v",
})
_CRITIQUE_VALUE_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--cl", "--cls", "--format", "--legacy-mode", "--timeout",
})
_CRITIQUE_READONLY_SUBCMDS: Final[frozenset[str]] = frozenset({
    "approval-status", "audit-description", "autoreview-findings",
    "check-description", "completion", "diff", "findings", "help", "info",
    "is-owner-of", "isownerof", "list-attention-set", "list-autoreview-runs",
    "list-comments", "presubmit-status", "search", "sem-search",
    "semantic-search", "similar-cls", "status", "stream", "suggest-reviewers",
    "version", "view", "view-autoreview-findings", "workspace-info",
})


def _extract_notify_values(args: Sequence[str]) -> list[str]:
    """Extracts `--notify` / `--notify=<val>` operands from `gerrit` args."""
    vals: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            break
        if tok.startswith("--notify="):
            vals.append(tok.split("=", 1)[1])
            idx += 1
        elif tok == "--notify":
            if idx + 1 < len(args):
                vals.append(args[idx + 1])
                idx += 2
            else:
                vals.append("")
                idx += 1
        elif ("=" in tok and
              tok.split("=", 1)[0] in GERRIT_COMMENTS_PUBLISH_VALUE_FLAGS):
            idx += 1
        elif tok in GERRIT_COMMENTS_PUBLISH_VALUE_FLAGS:
            idx += 2 if idx + 1 < len(args) else 1
        else:
            idx += 1
    return vals


def _has_stack_watch_ping(args: Sequence[str]) -> bool:
    """Returns True if `stack watch` requests `--ping` or `--ping-reviewers`."""
    for tok in args:
        if tok == "--":
            break
        if tok in ("--ping", "--ping-reviewers") or tok.startswith(
            ("--ping=", "--ping-reviewers=")):
            return True
    return False


def _is_dynamic_cli_token(tok: str, is_dyn: bool = False) -> bool:
    """Returns True if a subcommand/action token has shell expansion/quotes."""
    return (is_dyn or bool(DYNAMIC_INLINE_RE.search(tok)) or
            any(ch in tok for ch in ("$", "`", '"', "'", "\\")))


def _has_dynamic_flag_name(
    tok: str,
    is_dyn: bool,
    value_flags: Collection[str],
) -> bool:
    """Returns True if a `-...` flag token has dynamic expansion in its name."""
    if not tok.startswith("-") or tok == "--":
        return False
    if "=" in tok:
        return _is_dynamic_cli_token(tok.split("=", 1)[0], False)
    if not tok.startswith("--") and len(tok) >= 2 and tok[:2] in value_flags:
        return False
    return _is_dynamic_cli_token(tok, is_dyn)


def _extract_subcommand_positionals(
    args: Sequence[str],
    dyn_set: frozenset[int] = frozenset(),
) -> tuple[tuple[tuple[int, str], ...], str | None]:
    """Extracts `(idx, raw_tok)` positionals and rejects dynamic flag names."""
    out: list[tuple[int, str]] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            out.extend((i, args[i]) for i in range(idx + 1, len(args)))
            break
        if tok.startswith("-"):
            if _has_dynamic_flag_name(tok, idx in dyn_set,
                                      _GERRIT_CHILD_VALUE_FLAGS):
                return ((), tok)
            if ("=" not in tok and tok in _GERRIT_CHILD_VALUE_FLAGS and
                    idx + 1 < len(args)):
                idx += 2
                continue
            idx += 1
            continue
        out.append((idx, tok))
        idx += 1
    return (tuple(out), None)


def _gerrit_denial_detail(actor_policy: ActorPolicy) -> str:
    """Returns a contextual reason string for blocked `gerrit` CLI actions."""
    if actor_policy.remote_mutation_disabled:
        return ("disabled via AEMU_DISABLE_REMOTE_MUTATION; unset it on a "
                "verified account to re-enable review commands")
    if actor_policy.can_review_gerrit:
        return ("not in the interactive review allowlist; use Gerrit UI or "
                "'reply'/'comment'/'resolve'/'comments publish --notify=OWNER'")
    return "unverified/ambiguous actor; requires a verified human or role-agent session"


def _evaluate_gerrit_comments_publish(
    command: str, seg: ScannedShellSegment, tail: Sequence[str],
    actor_policy: ActorPolicy, allow_missing_notify_rewrite: bool,
) -> tuple[bool, str]:
    """Evaluates `gerrit comments publish` notify and actor-policy checks."""
    if not actor_policy.can_review_gerrit:
        return (False, f"{CURL_GUARD_PREFIX}: 'gerrit comments publish' is "
                f"blocked for actor {actor_policy.actor_kind.value!r} "
                f"({_gerrit_denial_detail(actor_policy)}).")
    notify_vals = _extract_notify_values(tail)
    if notify_vals:
        if all(v.upper() == "OWNER" for v in notify_vals):
            return (True, "Verified '--notify=OWNER' on gerrit comments publish")
        return (False, f"{CURL_GUARD_PREFIX}: 'gerrit comments publish' must "
                f"use '--notify=OWNER', got {notify_vals!r} (b/567559614).")
    if allow_missing_notify_rewrite and can_rewrite_gerrit_comments_publish(
            command, seg, actor_policy):
        return (True, "Deferred '--notify=OWNER' injection for gerrit comments publish.")
    return (False, f"{CURL_GUARD_PREFIX}: 'gerrit comments publish' must "
            "include '--notify=OWNER' so bot service accounts do not cause "
            "GMR email rejections (b/567559614).")


def _block_or_allow_gerrit_mutation(
    label: str,
    actor_policy: ActorPolicy,
    *,
    enforce_check_sub: str = "",
    allow_interactive_review: bool = False,
) -> tuple[bool, str]:
    """Applies `ActorPolicy` check to a mutating `gerrit` command."""
    if actor_policy.can_mutate_remote:
        if (actor_policy.state_gate_mode == StateGateMode.ENFORCE and
                enforce_check_sub in _GERRIT_ENFORCE_BLOCKED_SUBCMDS):
            return (
                False,
                f"{CURL_GUARD_PREFIX}: '{label}' is blocked under "
                "ENFORCE state-gate mode.",
            )
        return (True, f"Allowed autonomous '{label}'.")
    if (allow_interactive_review and actor_policy.can_review_gerrit and
            enforce_check_sub not in _GERRIT_ENFORCE_BLOCKED_SUBCMDS):
        return (True, f"Allowed interactive review '{label}'.")
    return (False, f"{CURL_GUARD_PREFIX}: '{label}' is blocked for actor "
            f"{actor_policy.actor_kind.value!r} ({_gerrit_denial_detail(actor_policy)}).")


def _evaluate_gerrit_grouped_subcmd(
    command: str,
    seg: ScannedShellSegment,
    sub: str,
    tail: Sequence[str],
    actor_policy: ActorPolicy,
    *,
    allow_missing_notify_rewrite: bool,
    dynamic_indices: Collection[int] = (),
) -> tuple[bool, str] | None:
    """Evaluates grouped `gerrit` subcommands (`comments`, `reviewers`, etc.)."""
    dyn_set = frozenset(dynamic_indices)
    pos, dyn_flag = _extract_subcommand_positionals(tail, dyn_set)
    if dyn_flag is not None:
        return (
            False,
            f"{CURL_GUARD_PREFIX}: Dynamic flag {dyn_flag!r} in "
            f"'gerrit {sub}' is prohibited.",
        )
    if pos:
        action_idx, action_raw = pos[0]
        if _is_dynamic_cli_token(action_raw, action_idx in dyn_set):
            return (
                False,
                f"{CURL_GUARD_PREFIX}: Dynamic action {action_raw!r} in "
                f"'gerrit {sub}' is prohibited.",
            )
        action = action_raw.lower()
    else:
        action = ""

    if sub == "messages":
        if action in ("", "list"):
            return None
        if action == "post":
            return (False, _UNSAFE_NOTIFY_MSG)
        return _block_or_allow_gerrit_mutation(f"gerrit messages {action}", actor_policy)

    if sub == "comments":
        if action == "publish":
            return _evaluate_gerrit_comments_publish(
                command, seg, tail, actor_policy, allow_missing_notify_rewrite)
        if action in ("", "list", "get"):
            return None
        if action in _COMMENTS_MUTATING_ACTIONS or action:
            return _block_or_allow_gerrit_mutation(
                f"gerrit comments {action}", actor_policy,
                allow_interactive_review=action in _COMMENTS_MUTATING_ACTIONS)
        return None

    if sub in _SIMPLE_GROUP_READONLY_ACTIONS:
        if action in _SIMPLE_GROUP_READONLY_ACTIONS[sub]:
            return None
        label = f"gerrit {sub} {action}" if action else f"gerrit {sub}"
        return _block_or_allow_gerrit_mutation(
            label, actor_policy, allow_interactive_review=(sub == "attention"))

    if sub == "reviewers":
        has_ready = any(t == "--ready" or t.startswith("--ready=") for t in tail)
        if action in ("", "list") and not has_ready:
            return None
        label = f"gerrit reviewers {action}" if action else "gerrit reviewers --ready"
        return _block_or_allow_gerrit_mutation(
            label, actor_policy, allow_interactive_review=True)

    if sub == "stack":
        if action == "watch":
            if _has_stack_watch_ping(tail):
                return _block_or_allow_gerrit_mutation(
                    "gerrit stack watch --ping / --ping-reviewers", actor_policy)
            return None
        if action in ("", "list", "pre-upload", "status"):
            return None
        return _block_or_allow_gerrit_mutation(
            f"gerrit stack {action}", actor_policy,
            allow_interactive_review=(action == "sync"))

    return None


_GROUPED_GERRIT_SUBCMDS: Final[frozenset[str]] = frozenset({
    "attention", "comments", "commit-message", "findings", "labels",
    "messages", "reviewers", "stack",
})


def evaluate_gerrit_subcommand(
    command: str,
    seg: ScannedShellSegment,
    sub_args: Sequence[str],
    actor_policy: ActorPolicy,
    *,
    allow_missing_notify_rewrite: bool,
    dynamic_indices: Collection[int] = (),
) -> tuple[bool, str] | None:
    """Evaluates normalized `gerrit <subcmd> ...` CLI arguments."""
    if not sub_args or is_pure_help_args(sub_args):
        return None
    rem, flag_err = strip_gerrit_leading_flags(sub_args)
    if flag_err is not None:
        return (False, f"{CURL_GUARD_PREFIX}: {flag_err}")
    if not rem or is_pure_help_args(rem):
        return None
    dyn_set = frozenset(dynamic_indices)
    sub_idx = len(sub_args) - len(rem)
    sub_raw = rem[0]
    if _is_dynamic_cli_token(sub_raw, sub_idx in dyn_set):
        return (
            False,
            f"{CURL_GUARD_PREFIX}: Dynamic gerrit subcommand {sub_raw!r} "
            "is prohibited.",
        )
    sub = sub_raw.lower()

    if sub == "vote":
        return (False, _UNSAFE_NOTIFY_MSG)

    if sub in _GROUPED_GERRIT_SUBCMDS:
        tail_dyn = frozenset(
            i - sub_idx - 1 for i in dyn_set if i > sub_idx)
        return _evaluate_gerrit_grouped_subcmd(
            command,
            seg,
            sub,
            rem[1:],
            actor_policy,
            allow_missing_notify_rewrite=allow_missing_notify_rewrite,
            dynamic_indices=tail_dyn,
        )

    if sub in _GERRIT_READONLY_SUBCMDS:
        return None

    return _block_or_allow_gerrit_mutation(
        f"gerrit {sub}",
        actor_policy,
        enforce_check_sub=sub,
        allow_interactive_review=(sub in _GERRIT_INTERACTIVE_REVIEW_SUBCMDS),
    )


def _strip_critique_leading_flags(args: Sequence[str]) -> tuple[str, ...]:
    """Strips known leading `critique` global flags before the subcommand."""
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--" or not tok.startswith("-"):
            break
        if tok in HELP_FLAGS:
            return tuple(args[idx:])
        if "=" in tok and tok.split("=", 1)[0] in _CRITIQUE_VALUE_GLOBAL_FLAGS:
            idx += 1
        elif tok in _CRITIQUE_BOOL_GLOBAL_FLAGS:
            idx += 1
        elif tok in _CRITIQUE_VALUE_GLOBAL_FLAGS and idx + 1 < len(args):
            idx += 2
        else:
            break
    return tuple(args[idx:])


def evaluate_critique_command(
    tail: Sequence[str],
    actor_policy: ActorPolicy,
    *,
    dynamic_indices: Collection[int] = (),
) -> tuple[bool, str] | None:
    """Allowlists read-only `critique` commands; guards mutations/legacy ops."""
    if not tail or is_pure_help_args(tail):
        return None
    rem = _strip_critique_leading_flags(tail)
    if not rem or is_pure_help_args(rem):
        return None
    dyn_set = frozenset(dynamic_indices)
    sub_idx = len(tail) - len(rem)
    sub_raw = rem[0]
    if _is_dynamic_cli_token(sub_raw, sub_idx in dyn_set):
        return (
            False,
            f"{CURL_GUARD_PREFIX}: Dynamic critique subcommand {sub_raw!r} "
            "is prohibited.",
        )
    sub = sub_raw.lower()
    if sub in ("help", "completion"):
        return None
    if sub == "readonly":
        child_pos = [
            (i, t) for i, t in enumerate(rem[1:], start=sub_idx + 1)
            if not t.startswith("-")
        ]
        if not child_pos:
            return None
        c_idx, c_raw = child_pos[0]
        if _is_dynamic_cli_token(c_raw, c_idx in dyn_set):
            return (
                False,
                f"{CURL_GUARD_PREFIX}: Dynamic critique readonly subcommand "
                f"{c_raw!r} is prohibited.",
            )
        c_sub = c_raw.lower()
        if c_sub in _CRITIQUE_READONLY_SUBCMDS:
            return None
        return _block_or_allow_gerrit_mutation(
            f"critique readonly {c_sub}", actor_policy)
    if sub in _CRITIQUE_READONLY_SUBCMDS:
        return None
    return _block_or_allow_gerrit_mutation(f"critique {sub}", actor_policy)


def evaluate_gerrilla_command(
    tail: Sequence[str],
    actor_policy: ActorPolicy,
) -> tuple[bool, str] | None:
    """Blocks `gerrilla` under non-mutating actor policies."""
    if is_pure_help_args(tail):
        return None
    if not actor_policy.can_mutate_remote:
        return (
            False,
            f"{CURL_GUARD_PREFIX}: 'gerrilla' is blocked for actor "
            f"{actor_policy.actor_kind.value!r} "
            "(remote Gerrit mutations via gerrilla are disabled).",
        )
    return (True, "Allowed autonomous 'gerrilla' invocation.")


def evaluate_chat_cli_command(
    exe: str,
    tail: Sequence[str],
    actor_policy: ActorPolicy,
) -> tuple[bool, str] | None:
    """Blocks outbound Google Chat CLI calls under non-mutating actors."""
    if is_pure_help_args(tail):
        return None
    if (tail and not tail[0].startswith("-") and
            tail[0].lower() in _CHAT_READONLY_SUBCMDS):
        return None
    if not actor_policy.can_mutate_remote:
        return (
            False,
            f"{CURL_GUARD_PREFIX}: Outbound Chat CLI '{exe}' is blocked for "
            f"actor {actor_policy.actor_kind.value!r}.",
        )
    return (True, f"Allowed autonomous Chat CLI '{exe}'.")
