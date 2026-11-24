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
"""Pure zero-I/O declarative option tables for `repo(1)` and `repo upload`.

Internal helper module matching `.repo/repo/main.py:98-222` and
`.repo/repo/subcmds/upload.py`; downstream callers should import via
`core.git_argv` (or `clients.git_service`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class ParsedRepoInvocation:
    """Immutable parsed representation of a `repo(1)` CLI invocation."""

    subcommand: str
    command_cwd: str
    is_help_or_query: bool = False
    mutates_head_or_refs: bool = True
    is_dry_run: bool = False
    is_current_branch: bool = False
    branch_override: str | None = None
    dest_branch: str | None = None
    topic: str | None = None
    auto_topic: bool = False
    hashtags: tuple[str, ...] = ()
    hashtag_branch: bool = False
    labels: tuple[str, ...] = ()
    patchset_description: str | None = None
    reviewers: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    push_options: tuple[str, ...] = ()
    normalized_push_options: tuple[str, ...] = ()
    no_emails: bool = False
    is_wip: bool = False
    is_private: bool = False
    is_ready: bool = False
    bypass_hooks: bool = False
    ignore_hooks: bool = False
    no_cert_checks: bool = False
    yes: bool = False
    jobs: str | None = None
    submanifest_path: str | None = None
    projects: tuple[str, ...] = ()
    positional_args: tuple[str, ...] = ()
    global_flags: tuple[str, ...] = ()
    unknown_tokens: tuple[str, ...] = ()
    unknown_reasons: tuple[str, ...] = ()
    has_unknown_flag_or_alias: bool = False

    def __post_init__(self) -> None:
        for attr in ("hashtags", "labels", "reviewers", "cc", "push_options",
                     "normalized_push_options", "projects", "positional_args",
                     "global_flags", "unknown_tokens", "unknown_reasons"):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))

    @property
    def all_push_options(self) -> tuple[str, ...]:
        """Returns normalized push options for `PushOptionPolicy` checks."""
        return self.normalized_push_options


# Built-in subcommands from `.repo/repo/subcmds/*.py` (+ `branch` alias).
BUILTIN_REPO_SUBCOMMANDS: Final[frozenset[str]] = frozenset({
    "abandon",
    "branch",
    "branches",
    "checkout",
    "cherry-pick",
    "config",
    "diff",
    "diffmanifests",
    "download",
    "forall",
    "gc",
    "grep",
    "help",
    "info",
    "init",
    "list",
    "manifest",
    "overview",
    "prune",
    "rebase",
    "selfupdate",
    "smartsync",
    "stage",
    "start",
    "status",
    "sync",
    "upload",
    "version",
    "wipe",
})

READ_ONLY_REPO_SUBCOMMANDS: Final[frozenset[str]] = frozenset({
    "branch",
    "branches",
    "diff",
    "diffmanifests",
    "grep",
    "help",
    "info",
    "list",
    "manifest",
    "overview",
    "status",
    "version",
})

REPO_EARLY_EXIT_GLOBALS: Final[frozenset[str]] = frozenset({
    "--help",
    "--help-all",
    "--show-toplevel",
    "--version",
    "-h",
})

REPO_BOOL_GLOBALS: Final[frozenset[str]] = frozenset({
    "--no-pager",
    "--paginate",
    "--time",
    "--trace",
    "--trace-python",
    "--trace-to-stderr",
    "-p",
})

REPO_VALUE_GLOBALS: Final[frozenset[str]] = frozenset({
    "--color",
    "--event-log",
    "--git-trace2-event-log",
    "--submanifest-path",
})

REPO_COLOR_CHOICES: Final[frozenset[str]] = frozenset({
    "always",
    "auto",
    "never",
})

UPLOAD_LONG_VALUE_FLAGS: Final[Mapping[str, str]] = MappingProxyType({
    "--br": "branch",
    "--branch": "branch",
    "--cc": "cc",
    "--dest": "dest",
    "--destination": "dest",
    "--hashtag": "hashtags",
    "--ht": "hashtags",
    "--jobs": "jobs",
    "--label": "labels",
    "--patchset-description": "pd",
    "--pd": "pd",
    "--push-option": "push_option",
    "--re": "reviewers",
    "--reviewers": "reviewers",
    "--topic": "topic",
})

UPLOAD_SHORT_VALUES: Final[Mapping[str, str]] = MappingProxyType({
    "D": "dest",
    "j": "jobs",
    "l": "labels",
    "o": "push_option",
})

UPLOAD_BOOL_NOOP_FLAGS: Final[frozenset[str]] = frozenset({
    "--all-manifests",
    "--fix",
    "--ignore-remote-commits",
    "--ignore-untracked-files",
    "--no-ignore-untracked-files",
    "--no-outer-manifest",
    "--no-this-manifest-only",
    "--outer-manifest",
    "--quiet",
    "--this-manifest-only",
    "--verbose",
    "--verify",
})

UPLOAD_BOOL_FLAG_ATTRS: Final[Mapping[str,
                                      tuple[str, bool]]] = (MappingProxyType({
                                          "--cbr": ("is_current_branch", True),
                                          "--current-branch":
                                              ("is_current_branch", True),
                                          "--dry-run": ("is_dry_run", True),
                                          "--hashtag-branch":
                                              ("hashtag_branch", True),
                                          "--help": ("is_help_or_query", True),
                                          "--htb": ("hashtag_branch", True),
                                          "--ne": ("no_emails", True),
                                          "--no-cert-checks":
                                              ("no_cert_checks", True),
                                          "--no-current-branch":
                                              ("is_current_branch", False),
                                          "--no-emails": ("no_emails", True),
                                          "--no-verify": ("bypass_hooks", True),
                                          "--private": ("is_private", True),
                                          "--ready": ("is_ready", True),
                                          "--topic-branch":
                                              ("auto_topic", True),
                                          "--wip": ("is_wip", True),
                                          "--yes": ("yes", True),
                                      }))

UPLOAD_SHORT_BOOL_ATTRS: Final[Mapping[str, str]] = MappingProxyType({
    "c": "is_current_branch",
    "h": "is_help_or_query",
    "n": "is_dry_run",
    "p": "is_private",
    "r": "is_ready",
    "t": "auto_topic",
    "w": "is_wip",
    "y": "yes",
})

UPLOAD_LIST_VALUE_ATTRS: Final[frozenset[str]] = frozenset({
    "cc",
    "hashtags",
    "labels",
    "reviewers",
})

UPLOAD_SCALAR_VALUE_ATTRS: Final[Mapping[str, str]] = MappingProxyType({
    "branch": "branch_override",
    "dest": "dest_branch",
    "jobs": "jobs",
    "pd": "patchset_description",
    "topic": "topic",
})
