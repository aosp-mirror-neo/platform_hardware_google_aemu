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
"""Pure zero-I/O `git(1)` global and `git commit` option tables.

Internal helper module; downstream callers should import via `core.git_argv`.
Tables are verified against `git version 2.56.1.750.gf70dc682cf-goog` using
`git commit --git-completion-helper-all` (78 canonical long options: 2
non-negatable value options plus 38 negatable `--<stem>` / `--no-<stem>` pairs;
excludes nonexistent `--detach` and keeps `--help`/`--help-all` outside
prefix-abbreviation matching).
"""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

# Pre-subcommand `git(1)` global options (`git.c:157-370`).
GIT_EARLY_EXIT_QUERY_FLAGS: Final[frozenset[str]] = frozenset({
    "--exec-path",
    "--help",
    "--html-path",
    "--info-path",
    "--list-cmds",
    "--man-path",
    "--version",
    "-h",
    "-v",
})

GIT_BOOL_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--bare",
    "--glob-pathspecs",
    "--icase-pathspecs",
    "--literal-pathspecs",
    "--no-advice",
    "--no-lazy-fetch",
    "--no-optional-locks",
    "--no-pager",
    "--no-replace-objects",
    "--no-super-prefix",
    "--noglob-pathspecs",
    "--paginate",
    "-P",
    "-p",
})

# Long pre-subcommand global flags that accept both `--flag=val` and
# `--flag val` forms (`git.c:157-370`).
GIT_LONG_EQ_VALUE_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--attr-source",
    "--config-env",
    "--git-dir",
    "--namespace",
    "--super-prefix",
    "--work-tree",
})

# All pre-subcommand global flags that consume a separate following argv token
# (`GIT_LONG_EQ_VALUE_GLOBAL_FLAGS` plus space-only `-c`, `-C`, `--shallow-file`).
GIT_GLOBAL_VALUE_FLAGS: Final[frozenset[str]] = (
    GIT_LONG_EQ_VALUE_GLOBAL_FLAGS | frozenset({"-c", "-C", "--shallow-file"}))

# Help-only exact long options (`parse-options` rejects `--h`/`--he`/`--hel`).
COMMIT_HELP_LONG_FLAGS: Final[frozenset[str]] = frozenset({
    "--help",
    "--help-all",
})

# Four disjoint `git commit` option-stem partitions (`builtin/commit.c`,
# verified against git 2.56.1). Derived sets below share zero duplicated stems.
_NON_NEGATABLE_VALUE_BASES: Final[tuple[str, ...]] = (
    "inter-hunk-context",
    "unified",
)

_NEGATABLE_VALUE_BASES: Final[tuple[str, ...]] = (
    "author",
    "cleanup",
    "date",
    "file",
    "fixup",
    "message",
    "pathspec-from-file",
    "reedit-message",
    "reuse-message",
    "squash",
    "template",
    "trailer",
)

_NEGATABLE_OPT_VALUE_BASES: Final[tuple[str, ...]] = (
    "gpg-sign",
    "untracked-files",
)

_NEGATABLE_BOOL_BASES: Final[tuple[str, ...]] = (
    "ahead-behind",
    "all",
    "allow-empty",
    "allow-empty-message",
    "amend",
    "branch",
    "dry-run",
    "edit",
    "include",
    "interactive",
    "long",
    "null",
    "only",
    "patch",
    "pathspec-file-nul",
    "porcelain",
    "post-rewrite",
    "quiet",
    "reset-author",
    "short",
    "signoff",
    "status",
    "verbose",
    "verify",
)

_COMMIT_NEGATABLE_BASES: Final[tuple[str, ...]] = (_NEGATABLE_VALUE_BASES +
                                                   _NEGATABLE_OPT_VALUE_BASES +
                                                   _NEGATABLE_BOOL_BASES)

# Required-argument `git commit` long options (`builtin/commit.c`).
COMMIT_VALUE_LONG_FLAGS: Final[frozenset[str]] = frozenset(
    f"--{name}" for name in (_NON_NEGATABLE_VALUE_BASES +
                             _NEGATABLE_VALUE_BASES))

# Optional-argument long options accepting `=<value>` without taking next argv.
COMMIT_OPTIONAL_VALUE_LONG_FLAGS: Final[frozenset[str]] = frozenset(
    f"--{name}" for name in _NEGATABLE_OPT_VALUE_BASES)

# Canonical 78 `git commit` long options (2 non-negatable + 38 * 2 negatable).
COMMIT_ALL_LONG_FLAGS: Final[frozenset[str]] = (
    frozenset(f"--{name}" for name in _NON_NEGATABLE_VALUE_BASES) |
    frozenset(f"--{name}" for name in _COMMIT_NEGATABLE_BASES) |
    frozenset(f"--no-{name}" for name in _COMMIT_NEGATABLE_BASES))

# Short option chars (`git commit -h`): bool, required-arg, and optional-arg.
COMMIT_SHORT_BOOL_CHARS: Final[frozenset[str]] = frozenset("aehinopqsvz")
COMMIT_SHORT_VALUE_CHARS: Final[frozenset[str]] = frozenset("CFUcmt")
COMMIT_SHORT_OPTIONAL_CHARS: Final[frozenset[str]] = frozenset({"S", "u"})


def resolve_long_flag_prefix(
    flag: str,
    candidates: AbstractSet[str] = COMMIT_ALL_LONG_FLAGS,
) -> str | None:
    """Resolves exact match or unambiguous `--prefix` (`parse-options`)."""
    if flag in candidates:
        return flag
    if len(flag) < 3 or not flag.startswith("--"):
        return None
    matches = [c for c in candidates if c.startswith(flag)]
    return matches[0] if len(matches) == 1 else None


__all__: Final[tuple[str, ...]] = (
    "COMMIT_ALL_LONG_FLAGS",
    "COMMIT_HELP_LONG_FLAGS",
    "COMMIT_OPTIONAL_VALUE_LONG_FLAGS",
    "COMMIT_SHORT_BOOL_CHARS",
    "COMMIT_SHORT_OPTIONAL_CHARS",
    "COMMIT_SHORT_VALUE_CHARS",
    "COMMIT_VALUE_LONG_FLAGS",
    "GIT_BOOL_GLOBAL_FLAGS",
    "GIT_EARLY_EXIT_QUERY_FLAGS",
    "GIT_GLOBAL_VALUE_FLAGS",
    "GIT_LONG_EQ_VALUE_GLOBAL_FLAGS",
    "resolve_long_flag_prefix",
)
