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
"""Pure zero-I/O read-only `git(1)` subcommand side-effect scanners.

Internal helper module; downstream callers should import via `core.git_argv`
(or `clients.git_service`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from core.git_argv_config import (
    collect_positional_only,
    consume_short_opt_value,
    is_standalone_help_args,
)
from core.git_argv_policy import Stage2Result

__PURE_ZERO_IO__: Final[bool] = True

READ_ONLY_GIT_SUBCOMMANDS: Final[frozenset[str]] = frozenset({
    "blame",
    "cat-file",
    "describe",
    "diff",
    "diff-files",
    "diff-index",
    "diff-tree",
    "for-each-ref",
    "grep",
    "help",
    "log",
    "ls-files",
    "ls-tree",
    "rev-list",
    "rev-parse",
    "shortlog",
    "show",
    "status",
    "version",
})

_DIFF_OUTPUT_SUBCOMMANDS: Final[frozenset[str]] = frozenset({
    "diff",
    "diff-files",
    "diff-index",
    "diff-tree",
    "log",
    "show",
})

_GREP_SHORT_VALUE_CHARS: Final[frozenset[str]] = frozenset(
    {"A", "B", "C", "e", "f", "m"})
_GREP_LONG_VALUE_FLAGS: Final[frozenset[str]] = frozenset({
    "--after-context",
    "--before-context",
    "--context",
    "--max-count",
    "--max-depth",
    "--parent-basename",
    "--threads",
})

_DIFF_VALUE_LONG_FLAGS: Final[frozenset[str]] = frozenset({
    "--diff-filter",
})

# Revision-walking options that accept a separate next token only in `log`/`show`.
_REVISION_VALUE_LONG_FLAGS: Final[frozenset[str]] = frozenset({
    "--after",
    "--author",
    "--before",
    "--committer",
    "--date",
    "--grep",
    "--max-count",
    "--since",
    "--skip",
    "--until",
})


def _is_grep_open_files_in_pager_flag(tok: str) -> bool:
    """Matches `--open-files-in-pager` and unambiguous `parse_options` prefixes."""
    head = tok.split("=", 1)[0]
    return head.startswith("--op") and "--open-files-in-pager".startswith(head)


def _scan_grep_pager_flags(args: Sequence[str], res: Stage2Result) -> None:
    """Flags `git grep -O`/`--open-files-in-pager` command-execution options."""
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            return
        if _is_grep_open_files_in_pager_flag(tok):
            res.unsafe_reasons.append(
                f"Disallowed 'git grep' pager option {tok!r}; "
                "'-O'/'--open-files-in-pager' can execute arbitrary commands.")
            res.mutates_head_or_refs = True
            idx += 1
        elif tok in _GREP_LONG_VALUE_FLAGS and idx + 1 < len(args):
            idx += 2
        elif tok.startswith("-") and not tok.startswith("--") and tok != "-":
            chars, step = tok[1:], 1
            for pos, ch in enumerate(chars):
                if ch == "O":
                    res.unsafe_reasons.append(
                        f"Disallowed 'git grep' pager option {tok!r}; "
                        "'-O' can execute arbitrary pager commands.")
                    res.mutates_head_or_refs = True
                    break
                if ch in _GREP_SHORT_VALUE_CHARS:
                    _, step = consume_short_opt_value(chars, pos, args, idx)
                    break
            idx += step
        else:
            idx += 1


def _scan_diff_log_unsafe_flags(
    subcmd: str,
    args: Sequence[str],
    res: Stage2Result,
) -> None:
    """Flags `--output[=]` file writes and `--ext-diff` external diff calls."""
    is_rev_subcmd = subcmd in ("log", "show")
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            return
        if tok == "--output" or tok.startswith("--output="):
            res.unsafe_reasons.append(
                f"Disallowed 'git {subcmd}' file-write option {tok!r}; "
                "'--output' writes or truncates files on disk.")
            res.mutates_head_or_refs = True
            idx += 2 if (tok == "--output" and idx + 1 < len(args)) else 1
        elif tok == "--ext-diff":
            res.unsafe_reasons.append(
                f"Disallowed 'git {subcmd}' option '--ext-diff'; external "
                "diff helpers can execute arbitrary commands.")
            res.mutates_head_or_refs = True
            idx += 1
        elif tok in _DIFF_VALUE_LONG_FLAGS and idx + 1 < len(args):
            idx += 2
        elif is_rev_subcmd and tok in _REVISION_VALUE_LONG_FLAGS and idx + 1 < len(
                args):
            idx += 2
        elif tok in ("-S", "-G") and idx + 1 < len(args):
            idx += 2
        elif is_rev_subcmd and tok in ("-n", "-L") and idx + 1 < len(args):
            idx += 2
        else:
            idx += 1


def parse_readonly_subcmd(subcmd: str, args: Sequence[str]) -> Stage2Result:
    """Validates allowlisted read-only `git` subcommands for side effects."""
    res = Stage2Result(positional=collect_positional_only(args),
                       is_help_or_query=(subcmd in ("help", "version") or
                                         is_standalone_help_args(args)),
                       mutates_head_or_refs=False)
    if subcmd == "grep":
        _scan_grep_pager_flags(args, res)
    elif subcmd in _DIFF_OUTPUT_SUBCOMMANDS:
        _scan_diff_log_unsafe_flags(subcmd, args, res)
    return res
