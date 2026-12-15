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
"""Pure zero-I/O allowlist and flag tables for Gerrit/CURL/emu-dev-cli guards."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

CURL_GUARD_PREFIX: Final[str] = "Blocked by AEMU Harness Gerrit Guardrail"
EMU_CLI_EXES: Final[frozenset[str]] = frozenset({"emu-dev-cli", "emu_dev_cli"})
GOB_CURL_EXES: Final[frozenset[str]] = frozenset({"gob-curl", "gob_curl"})
CURL_EXES: Final[frozenset[str]] = frozenset({"curl"}) | GOB_CURL_EXES

GERRIT_CLI_EXES: Final[frozenset[str]] = frozenset({
    "gemini-agents-gerrit",
    "gerrit",
})
GERRIT_BOOL_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--debug",
    "--dry-run",
    "--json",
    "--no-color",
    "--quiet",
    "--staging",
    "--verbose",
    "--yes",
    "-q",
    "-v",
    "-y",
})
GERRIT_VALUE_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--config",
    "--format",
    "--gerrit-addr",
    "--gitiles-addr",
    "--host",
})
# Shared value flags common across grouped `gerrit` subcommands.
GERRIT_SHARED_VALUE_FLAGS: Final[frozenset[str]] = (
    GERRIT_VALUE_GLOBAL_FLAGS
    | frozenset({"--change", "--patchset", "--repo", "--revision"}))

_COMMENTS_BASE_VALUE_FLAGS: Final[frozenset[str]] = (
    GERRIT_SHARED_VALUE_FLAGS
    | frozenset({
        "--add-to-attention-set",
        "--batch-payload",
        "--comment-id",
        "--context-lines",
        "--end",
        "--end-char",
        "--end-line",
        "--file",
        "--line",
        "--message",
        "--notify",
        "--output",
        "--reason",
        "--start",
        "--start-char",
        "--start-line",
        "--tag",
        "-m",
    }))

# Read-only top-level subcommands across Go `gerrit` (including Cobra aliases)
# and `emu-dev-cli gerrit`.
GERRIT_READONLY_SUBCMDS: Final[frozenset[str]] = frozenset({
    "blame",
    "capabilities",
    "cat",
    "change",
    "change-detail",
    "change-files",
    "change_detail",
    "change_files",
    "changes",
    "check-submit",
    "checkout",
    "checks",
    "checksubmit",
    "commit",
    "commit-log",
    "completion",
    "conversations",
    "detail",
    "details",
    "diff",
    "experts",
    "fetch-commit",
    "file-experts",
    "files",
    "find-experts",
    "get",
    "get-rationale",
    "git-blame",
    "gitiles-blame",
    "gitiles-commit",
    "gitiles-diff",
    "gitiles-log",
    "help",
    "info",
    "list",
    "list-files",
    "log",
    "patch",
    "query",
    "related",
    "repo-diff",
    "resume",
    "search",
    "show",
    "show-commit",
    "status",
    "stream",
    "ui",
    "version",
    "view",
    "wait",
    "watch",
})

_COMMIT_MSG_VALUE_FLAGS: Final[frozenset[str]] = (
    GERRIT_SHARED_VALUE_FLAGS
    | frozenset({
        "--committer-email", "--file", "--message", "--notify", "-f", "-m",
    }))
# Scoped per-group flags that always consume the following operand token.
# Prevents cross-subcommand boolean-vs-value collisions (`--drafts` is boolean
# on parent `comments` and a string flag on `comments publish`; `--cc` is
# boolean on `reviewers suggest` and a string slice on `reviewers add`).
GROUP_CHILD_VALUE_FLAGS: Final[Mapping[str, frozenset[str]]] = MappingProxyType({
    "attention":
        GERRIT_SHARED_VALUE_FLAGS
        | frozenset({"--add", "--reason", "--remove", "--user"}),
    "code-owners":
        GERRIT_SHARED_VALUE_FLAGS
        | frozenset({"--branch", "--file", "--limit", "--path", "--project",
                     "--seed"}),
    "comments": _COMMENTS_BASE_VALUE_FLAGS,
    "commit-message": _COMMIT_MSG_VALUE_FLAGS,
    "commit-msg": _COMMIT_MSG_VALUE_FLAGS,
    "findings":
        GERRIT_SHARED_VALUE_FLAGS
        | frozenset({
            "--category", "--end-line", "--file", "--message", "--path",
            "--payload", "--severity", "--start-line",
        }),
    "labels": GERRIT_SHARED_VALUE_FLAGS | frozenset({"--branch"}),
    "messages":
        GERRIT_SHARED_VALUE_FLAGS | frozenset({"--message", "--user", "-m"}),
    "reviewers":
        GERRIT_SHARED_VALUE_FLAGS
        | frozenset({"--limit", "--mdb", "--query", "--reviewer"}),
    "stack":
        GERRIT_SHARED_VALUE_FLAGS
        | frozenset({
            "--base", "--branch", "--check", "--commit", "--message-file",
            "--onto", "--ping", "--poll-interval", "--remote", "--state-file",
            "--timeout", "--topic",
        }),
})
# Shorthand/child flags valid ONLY AFTER resolving a specific action verb.
_ACTION_EXTRA_VALUE_FLAGS: Final[Mapping[tuple[str, str], frozenset[str]]] = (
    MappingProxyType({
        ("code-owners", "list"): frozenset({"-n"}),
        ("code-owners", "suggest"): frozenset({"-n"}),
        ("comments", "publish"): frozenset({"--drafts"}),
        ("reviewers", "add"): frozenset({"--cc"}),
        ("reviewers", "suggest"): frozenset({"-n", "-q"}),
    }))


def get_group_value_flags(sub: str, *, action: str = "") -> frozenset[str]:
    """Returns exact value flags taking an operand for grouped `sub`/`action`."""
    base = GROUP_CHILD_VALUE_FLAGS.get(sub, GERRIT_SHARED_VALUE_FLAGS)
    if not action:
        return base
    extra = _ACTION_EXTRA_VALUE_FLAGS.get((sub, action))
    return base if extra is None else (base | extra)


GERRIT_ENFORCE_BLOCKED_SUBCMDS: Final[frozenset[str]] = frozenset({
    "abandon",
    "submit",
})
# Interactive review subcommands kept in parity with
# `GERRIT_AUTONOMOUS_MUTATION_ROUTES` in `curl_route_matcher.py`.
GERRIT_INTERACTIVE_REVIEW_SUBCMDS: Final[frozenset[str]] = frozenset({
    "comment",
    "hashtags",
    "reply",
    "resolve",
    "review",
    "topic",
    "upload",
})
COMMENTS_MUTATING_ACTIONS: Final[frozenset[str]] = frozenset({
    "delete",
    "discard-drafts",
    "post",
    "publish",
    "reply",
    "resolve",
    "update",
})
_COMMIT_MSG_READONLY_ACTIONS: Final[frozenset[str]] = frozenset({
    "",
    "get",
    "read",
    "show",
    "view",
})
SIMPLE_GROUP_READONLY_ACTIONS: Final[Mapping[str, frozenset[str]]] = (
    MappingProxyType({
        "code-owners": frozenset({"", "list", "status", "suggest"}),
        "commit-message": _COMMIT_MSG_READONLY_ACTIONS,
        "commit-msg": _COMMIT_MSG_READONLY_ACTIONS,
        "findings": frozenset({"", "list", "get"}),
        "labels": frozenset({"", "list"}),
    }))
CUSTOM_GROUPED_SUBCMDS: Final[frozenset[str]] = frozenset({
    "attention",
    "comments",
    "messages",
    "reviewers",
    "stack",
})
# Grouped subcommands whose post-action flags can alter mutation semantics
# (`--add`/`--remove`, `--notify`, `--ready`, `--ping`/`--presubmit`).
# Dynamic `phase2.pos_before_sep` args (post-action positionals before `--`)
# are rejected here so `"$EXTRA"` cannot smuggle a mutating flag; verb-only
# groups (`messages`, `code-owners`, `commit-message`, `commit-msg`,
# `findings`, `labels`) depend solely on the resolved action verb.
FLAG_GATED_GROUP_SUBCMDS: Final[frozenset[str]] = frozenset({
    "attention",
    "comments",
    "reviewers",
    "stack",
})
GROUPED_GERRIT_SUBCMDS: Final[frozenset[str]] = (
    frozenset(SIMPLE_GROUP_READONLY_ACTIONS.keys()) | CUSTOM_GROUPED_SUBCMDS)

__all__ = [
    "COMMENTS_MUTATING_ACTIONS",
    "CURL_EXES",
    "CURL_GUARD_PREFIX",
    "CUSTOM_GROUPED_SUBCMDS",
    "EMU_CLI_EXES",
    "FLAG_GATED_GROUP_SUBCMDS",
    "GERRIT_BOOL_GLOBAL_FLAGS",
    "GERRIT_CLI_EXES",
    "GERRIT_ENFORCE_BLOCKED_SUBCMDS",
    "GERRIT_INTERACTIVE_REVIEW_SUBCMDS",
    "GERRIT_READONLY_SUBCMDS",
    "GERRIT_SHARED_VALUE_FLAGS",
    "GERRIT_VALUE_GLOBAL_FLAGS",
    "GOB_CURL_EXES",
    "GROUPED_GERRIT_SUBCMDS",
    "GROUP_CHILD_VALUE_FLAGS",
    "SIMPLE_GROUP_READONLY_ACTIONS",
    "get_group_value_flags",
]
