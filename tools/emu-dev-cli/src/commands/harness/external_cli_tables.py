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
"""Pure zero-I/O allowlist tables for `critique`, `gerrilla`, `gchat`, and `chat-cli`.

Go `gchat` snapshot audited `2026-11-23` against
`google3/learning/gemini/agents/clis/gchat/*.go`,
`google3/learning/gemini/agents/clis/common/stream/stream.go`, and
`google3/learning/gemini/agents/clis/common/kopi/kopi_internal.go` covering:
`Bool`/`BoolVar`, `String`/`Int`/`Int32`/`Int64`/`Uint`/`Uint64`/`Float64`/
`Duration`/`StringSlice`/`StringArray` `*Var`/`*VarP` (no `NoOptDefVal` flags),
`protopflag.EnumVar` (`--state`), `kopi.RegisterResultLimitFlags`,
`stream.NewCommand`, and `SetNormalizeFunc` flag aliases.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

CRITIQUE_EXES: Final[frozenset[str]] = frozenset({
    "critique",
    "gemini-agents-critique",
})
GERRILLA_EXES: Final[frozenset[str]] = frozenset({"gerrilla"})
# Authoritative `learning/gemini/agents/clis/gchat` binary basenames (distinct
# from generic `chat-cli` aliases for verified flags & `VarP` short flags).
GCHAT_BIN_EXES: Final[frozenset[str]] = frozenset({
    "gchat",
    "gemini-agents-gchat",
})
CHAT_CLI_EXES: Final[frozenset[str]] = frozenset({
    "chat-cli",
    "chat_cli",
    "gchat",
    "gchat-cli",
    "gchat_cli",
    "gemini-agents-gchat",
})

# Root persistent flags from `learning/gemini/agents/clis/gchat/gchat.go`.
# Intentionally excludes `--target_user` so user-impersonation fails closed.
CHAT_BOOL_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--enable_local_proxy",
    "--json",
    "--use_stubby_auth",
})
CHAT_VALUE_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--legacy-mode",
    "--message_prefix",
    "--project_number",
})
# Cobra persistent impersonation flags rejected anywhere before `--` in `gchat`.
CHAT_BLOCKED_PERSISTENT_FLAGS: Final[frozenset[str]] = frozenset({
    "--target-user",
    "--target_user",
})
# Verified zero-arity `Bool`/`BoolVar` flags in Go `gchat` (2026-11-23 snapshot).
# Strictly gated on `exe in GCHAT_BIN_EXES` and disjoint from
# `GCHAT_VERIFIED_VALUE_FLAGS`.
GCHAT_VERIFIED_BOOL_FLAGS: Final[frozenset[str]] = (
    CHAT_BOOL_GLOBAL_FLAGS
    | frozenset({
        "--clear",
        "--collapse_thread_key_to_space",
        "--enable-citations",
        "--enable_dm_threading",
        "--external-user-allowed",
        "--filter_by_notification_settings",
        "--force",
        "--ignore-sharing-checks",
        "--include-notification-settings",
        "--include_token",
        "--inline_thread_history",
        "--markdown",
        "--no-thread",
        "--no_inherit_thread",
        "--no_thread",
        "--observe_only",
        "--only_reply_when_mentioned",
        "--quiet-thoughts",
        "--quote_top_level",
        "--show_as_active",
        "--silent",
        "--skill_reply_footer",
        "--validate",
    }))
# Verified non-boolean long value flags registered in Go `gchat` (2026-11-23).
# No-boolean-collision invariant: `_find_blocked_chat_flag` skips `tail[i + 1]`
# strictly on exact, case-sensitive matches (`--flag "$VAR"`). Never add
# `Bool`/`BoolVar` or single-dash short flags here.
GCHAT_VERIFIED_VALUE_FLAGS: Final[frozenset[str]] = (
    CHAT_VALUE_GLOBAL_FLAGS
    | frozenset({
        "--ack_reaction",
        "--action",
        "--agency-config-id",
        "--attachment",
        "--attachment_path",
        "--attachment_ref",
        "--button",
        "--card-id",
        "--cards_json",
        "--command",
        "--concurrency",
        "--datetime",
        "--days",
        "--description",
        "--display-name",
        "--dm_welcome_message",
        "--emoji",
        "--endpoint",
        "--file",
        "--filename",
        "--filter",
        "--filter-type",
        "--forward_message",
        "--forward_space",
        "--from",
        "--group",
        "--history-state",
        "--hours",
        "--ignore_card_ids",
        "--ignore_user_ids",
        "--in",
        "--index",
        "--input",
        "--input-file",
        "--input_file",
        "--interval",
        "--item",
        "--kopi-target",
        "--limit",
        "--linger",
        "--mandatory-keywords",
        "--mandatory_keywords",
        "--max",
        "--max-results",
        "--max_inlined_thread_messages",
        "--max_results",
        "--member",
        "--mentions",
        "--message",
        "--message-id",
        "--message_id",
        "--min-setting",
        "--mute",
        "--name",
        "--optional-keywords",
        "--optional_keywords",
        "--order",
        "--out",
        "--output",
        "--output-file",
        "--output_file",
        "--page-size",
        "--page_size",
        "--page_token",
        "--param",
        "--participants",
        "--pool-size",
        "--pool_size",
        "--position",
        "--preview",
        "--project-number",
        "--project_id",
        "--pubsub_heartbeat_interval",
        "--queries",
        "--query",
        "--reaction_emojis",
        "--request-id",
        "--request_id",
        "--respond_to",
        "--role",
        "--scoring-keywords",
        "--scoring_keywords",
        "--section",
        "--setting",
        "--since",
        "--snippet-query",
        "--snippet_query",
        "--sort-by",
        "--sort_by",
        "--space",
        "--space_ids",
        "--spaces",
        "--state",
        "--target",
        "--text",
        "--thread",
        "--thread_key",
        "--timeout",
        "--topic_id",
        "--ttl",
        "--user",
        "--username",
        "--usernames",
        "--welcome_message",
        "--window",
        "--workers",
    }))
# Generic non-`gchat` long value flag aliases used strictly for `CHAT_CLI_EXES`
# outside `GCHAT_BIN_EXES` (screened so skipped operands never hide `--target_user`).
CHAT_GENERIC_VALUE_FLAG_ALIASES: Final[frozenset[str]] = frozenset({
    "--after",
    "--before",
    "--body",
    "--content",
    "--format",
    "--order-by",
    "--page-token",
    "--recipient",
    "--thread-key",
    "--title",
})
_SEMANTIC_SEARCH_SHORT_VALUE_FLAGS: Final[frozenset[str]] = frozenset({"-q"})
# Exact subcommand-scoped `VarP` short value flags from Go `gchat` (`dm.go`,
# `inbox.go`, `kopi.go`, and `stream.NewCommand` in `common/stream/stream.go`);
# gated strictly on `exe in GCHAT_BIN_EXES`.
GCHAT_SUBCMD_SHORT_VALUE_FLAGS: Final[Mapping[str, frozenset[str]]] = (
    MappingProxyType({
        "ai-search": _SEMANTIC_SEARCH_SHORT_VALUE_FLAGS,
        "dm-report": frozenset({"-o", "-w"}),
        "inbox-report": frozenset({"-o", "-p", "-w"}),
        "list-mentions": frozenset({"-m", "-o"}),
        "search-chat": _SEMANTIC_SEARCH_SHORT_VALUE_FLAGS,
        "search_chat": _SEMANTIC_SEARCH_SHORT_VALUE_FLAGS,
        "semantic-search": _SEMANTIC_SEARCH_SHORT_VALUE_FLAGS,
        "semantic_search": _SEMANTIC_SEARCH_SHORT_VALUE_FLAGS,
        "stream": frozenset({"-c", "-i", "-o"}),
    }))
# Leaf read-only subcommands for Go `gchat` (`gchatReadOnlyNames` in
# `learning/gemini/agents/clis/gchat/gchat.go` + Cobra `Aliases`) and generic
# chat-cli aliases. Excludes `"readonly"` (namespace verb handled by
# `evaluate_chat_cli_command`) and `"watch-events"` (exposes mutating `--force`
# subscription cleanup flags and is dual-registered under `mutate`).
CHAT_READONLY_SUBCMDS: Final[frozenset[str]] = frozenset({
    "ai-search",
    "dm-report",
    "download-attachment",
    "get",
    "get-availability",
    "get-bot-config",
    "get-custom-emoji",
    "get-direct-messages",
    "get-member",
    "get-message",
    "get-notification-setting",
    "get-read-state",
    "get-space",
    "get-space-email",
    "get-space-event",
    "get-thread-read-state",
    "help",
    "inbox-report",
    "list",
    "list-all-notification-settings",
    "list-custom-emojis",
    "list-events-subscriptions",
    "list-members",
    "list-mentions",
    "list-messages",
    "list-messages-by-thread",
    "list-pinned",
    "list-reactions",
    "list-section-items",
    "list-sections",
    "list-space-events",
    "list-spaces",
    "read",
    "read-messages",
    "read-thread",
    "replay",
    "resolve-emails",
    "resolve-space-emails",
    "scrape",
    "search",
    "search-chat",
    "search-messages",
    "search-spaces",
    "search_chat",
    "semantic-search",
    "semantic_search",
    "show",
    "status",
    "stream",
    "validate-message",
    "version",
    "watch",
})

CRITIQUE_BOOL_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--json",
    "--quiet",
    "--verbose",
    "-q",
    "-v",
})
CRITIQUE_VALUE_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--cl",
    "--cls",
    "--format",
    "--legacy-mode",
    "--timeout",
})
CRITIQUE_READONLY_SUBCMDS: Final[frozenset[str]] = frozenset({
    "approval-status",
    "attention-set",
    "audit-description",
    "autoreview-findings",
    "check-description",
    "checks",
    "cl",
    "cl-details",
    "completion",
    "describe",
    "details",
    "diff",
    "files",
    "findings",
    "get",
    "get-attention-set",
    "get-cl",
    "get-description",
    "get-presubmits",
    "help",
    "info",
    "is-owner",
    "is-owner-of",
    "isowner",
    "isownerof",
    "list-attention-set",
    "list-autoreview-runs",
    "list-comments",
    "list-files",
    "list-findings",
    "metadata",
    "presubmit",
    "presubmit-checks",
    "presubmit-status",
    "presubmits",
    "query",
    "search",
    "sem-search",
    "semantic-search",
    "semantic_search",
    "show",
    "show-cl",
    "similar-cls",
    "status",
    "stream",
    "suggest-reviewers",
    "version",
    "view",
    "view-autoreview-findings",
    "wait",
    "watch",
    "workspace-info",
})
# Cobra read-only aliases scoped strictly to `critique readonly <subcmd>`;
# at top level, legacy `critique attention` / `critique description` mutate CLs.
CRITIQUE_READONLY_NS_ONLY_SUBCMDS: Final[frozenset[str]] = frozenset({
    "attention",
    "description",
})

__all__ = [
    "CHAT_BLOCKED_PERSISTENT_FLAGS",
    "CHAT_BOOL_GLOBAL_FLAGS",
    "CHAT_CLI_EXES",
    "CHAT_GENERIC_VALUE_FLAG_ALIASES",
    "CHAT_READONLY_SUBCMDS",
    "CHAT_VALUE_GLOBAL_FLAGS",
    "CRITIQUE_BOOL_GLOBAL_FLAGS",
    "CRITIQUE_EXES",
    "CRITIQUE_READONLY_NS_ONLY_SUBCMDS",
    "CRITIQUE_READONLY_SUBCMDS",
    "CRITIQUE_VALUE_GLOBAL_FLAGS",
    "GCHAT_BIN_EXES",
    "GCHAT_SUBCMD_SHORT_VALUE_FLAGS",
    "GCHAT_VERIFIED_BOOL_FLAGS",
    "GCHAT_VERIFIED_VALUE_FLAGS",
    "GERRILLA_EXES",
]
