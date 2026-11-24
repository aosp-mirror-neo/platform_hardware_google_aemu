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
"""Pure zero-I/O Stage-2 `git(1)` subcommand mutability classifiers.

Internal helper module; downstream callers should import via `core.git_argv`
(or `clients.git_service`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from core.git_argv_commit_tables import (
    COMMIT_ALL_LONG_FLAGS,
    COMMIT_HELP_LONG_FLAGS,
    COMMIT_OPTIONAL_VALUE_LONG_FLAGS,
    COMMIT_SHORT_BOOL_CHARS,
    COMMIT_SHORT_OPTIONAL_CHARS,
    COMMIT_SHORT_VALUE_CHARS,
    COMMIT_VALUE_LONG_FLAGS,
    resolve_long_flag_prefix,
)
from core.git_argv_config import (
    collect_positional_only,
    consume_short_opt_value,
    is_standalone_help_args,
)
from core.git_argv_policy import Stage2Result

__PURE_ZERO_IO__: Final[bool] = True

CONFIG_QUERY_LONG_FLAGS: Final[frozenset[str]] = frozenset({
    "--get",
    "--get-all",
    "--get-regexp",
    "--get-urlmatch",
    "--list",
})
_CONFIG_SAFE_BOOL_LONG_FLAGS: Final[frozenset[str]] = frozenset({
    "--bool",
    "--bool-or-int",
    "--expiry-date",
    "--fixed-value",
    "--global",
    "--includes",
    "--int",
    "--local",
    "--name-only",
    "--no-includes",
    "--no-type",
    "--null",
    "--path",
    "--show-origin",
    "--show-scope",
    "--system",
    "--worktree",
})
CONFIG_VALUE_LONG_FLAGS: Final[frozenset[str]] = frozenset({
    "--blob",
    "--default",
    "--file",
    "--type",
})

# Disjoint `git branch` long-option partitions preventing order sensitivity.
_BRANCH_BARE_BOOL_FLAGS: Final[frozenset[str]] = frozenset({
    "--all",
    "--ignore-case",
    "--no-abbrev",
    "--no-color",
    "--no-column",
    "--omit-empty",
    "--quiet",
    "--remotes",
    "--verbose",
})
_BRANCH_INLINE_OPTARG_FLAGS: Final[frozenset[str]] = frozenset({
    "--abbrev",
    "--color",
    "--column",
})
_BRANCH_OPT_ARG_FLAGS: Final[frozenset[str]] = frozenset({
    "--contains",
    "--merged",
    "--no-contains",
    "--no-merged",
    "--points-at",
})
_BRANCH_REQ_VALUE_FLAGS: Final[frozenset[str]] = frozenset({
    "--format",
    "--sort",
})
_BRANCH_EQ_VALUE_FLAGS: Final[frozenset[str]] = (_BRANCH_INLINE_OPTARG_FLAGS |
                                                 _BRANCH_OPT_ARG_FLAGS |
                                                 _BRANCH_REQ_VALUE_FLAGS)

_CHECKOUT_SAFE_LONG: Final[frozenset[str]] = frozenset({
    "--force",
    "--ignore-skip-worktree-bits",
    "--no-overlay",
    "--no-progress",
    "--ours",
    "--overlay",
    "--progress",
    "--quiet",
    "--theirs",
})
_RESTORE_SAFE_LONG: Final[frozenset[str]] = frozenset({
    "--ignore-skip-worktree-bits",
    "--ignore-unmerged",
    "--merge",
    "--no-overlay",
    "--no-progress",
    "--ours",
    "--overlay",
    "--pathspec-file-nul",
    "--progress",
    "--quiet",
    "--theirs",
    "--worktree",
})
_RESTORE_VALUE_LONG: Final[frozenset[str]] = frozenset({
    "--conflict",
    "--pathspec-from-file",
    "--source",
})


def _consume_commit_long_flag(
    tok: str,
    args: Sequence[str],
    idx: int,
    res: Stage2Result,
) -> tuple[int, bool]:
    """Updates `res` for one `--...` `git commit` flag; returns `(step, invalid)`."""
    head, has_eq = tok.split("=", 1)[0], "=" in tok
    if head in COMMIT_HELP_LONG_FLAGS and not has_eq:
        res.is_help_or_query = True
        return (1, False)
    resolved = resolve_long_flag_prefix(head, COMMIT_ALL_LONG_FLAGS)
    if resolved is None:
        return (1, True)
    if resolved in COMMIT_VALUE_LONG_FLAGS:
        step = 2 if not has_eq and idx + 1 < len(args) else 1
        return (step, False)
    if has_eq:
        # Optional-value options accept `=<value>`; bool options reject it.
        return (1, resolved not in COMMIT_OPTIONAL_VALUE_LONG_FLAGS)
    if resolved == "--dry-run":
        res.is_dry_run = True
    elif resolved == "--no-dry-run":
        res.is_dry_run = False
    elif resolved == "--no-verify":
        res.no_verify = True
    elif resolved == "--verify":
        res.no_verify = False
    return (1, False)


def parse_commit_subcmd(args: Sequence[str]) -> Stage2Result:
    """Parses `git commit` argv without `STOP_AT_NON_OPTION`."""
    res = Stage2Result(mutates_head_or_refs=True)
    saw_invalid_opt = False
    idx = 0
    after_dd = False
    while idx < len(args):
        tok = args[idx]
        if after_dd or not tok.startswith("-") or tok == "-":
            res.positional.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_dd = True
            idx += 1
            continue
        if tok.startswith("--"):
            step, invalid = _consume_commit_long_flag(tok, args, idx, res)
            saw_invalid_opt = saw_invalid_opt or invalid
            idx += step
            continue
        chars, step = tok[1:], 1
        for pos, ch in enumerate(chars):
            if ch in COMMIT_SHORT_VALUE_CHARS:
                _, step = consume_short_opt_value(chars, pos, args, idx)
                break
            if ch in COMMIT_SHORT_OPTIONAL_CHARS:
                break
            if ch == "n":
                res.no_verify = True
            elif ch == "h":
                res.is_help_or_query = True
            elif ch not in COMMIT_SHORT_BOOL_CHARS:
                # Unrecognized short flags abort `git commit` before help.
                saw_invalid_opt = True
        idx += step
    if saw_invalid_opt:
        res.is_help_or_query = False
    res.mutates_head_or_refs = not res.is_help_or_query
    return res


def parse_checkout_subcmd(args: Sequence[str]) -> Stage2Result:
    """Allows pathspec-only `git checkout [<tree-ish>] -- <pathspec>...`."""
    res = Stage2Result(positional=collect_positional_only(args),
                       mutates_head_or_refs=True)
    if is_standalone_help_args(args):
        res.is_help_or_query = True
        res.mutates_head_or_refs = False
        return res
    if "--" not in args:
        return res
    dd_idx = list(args).index("--")
    before, after = args[:dd_idx], args[dd_idx + 1:]
    if not after:
        return res
    tree_ish_count = 0
    for tok in before:
        if not tok.startswith("-") or tok == "-":
            tree_ish_count += 1
            if tree_ish_count > 1:
                return res
        elif tok.startswith("--"):
            if tok not in _CHECKOUT_SAFE_LONG:
                return res
        elif any(ch not in ("f", "q") for ch in tok[1:]):
            return res
    res.mutates_head_or_refs = False
    return res


def parse_restore_subcmd(args: Sequence[str]) -> Stage2Result:
    """Allows working-tree `git restore` without `--staged`/`-b`/`-B`."""
    res = Stage2Result(mutates_head_or_refs=True)
    idx, after_dd, has_pathspec_file, unsafe = 0, False, False, False
    while idx < len(args):
        tok = args[idx]
        if after_dd or not tok.startswith("-") or tok == "-":
            res.positional.append(tok)
            idx += 1
        elif tok == "--":
            after_dd = True
            idx += 1
        elif tok.startswith("--"):
            if tok == "--help":
                res.is_help_or_query = True
                idx += 1
            elif tok in _RESTORE_SAFE_LONG:
                idx += 1
            elif "=" in tok and tok.split("=", 1)[0] in _RESTORE_VALUE_LONG:
                if tok.startswith("--pathspec-from-file="):
                    has_pathspec_file = True
                idx += 1
            elif tok in _RESTORE_VALUE_LONG and idx + 1 < len(args):
                if tok == "--pathspec-from-file":
                    has_pathspec_file = True
                idx += 2
            else:
                unsafe = True
                idx += 1
        else:
            chars, step = tok[1:], 1
            for pos, ch in enumerate(chars):
                if ch == "s":
                    val, step = consume_short_opt_value(chars, pos, args, idx)
                    if val is None:
                        unsafe = True
                    break
                if ch == "h":
                    res.is_help_or_query = True
                elif ch not in ("W", "q", "m"):
                    unsafe = True
                    break
            idx += step
    if unsafe:
        res.is_help_or_query = False
    elif res.is_help_or_query or res.positional or has_pathspec_file:
        res.mutates_head_or_refs = False
    return res


def parse_config_subcmd(args: Sequence[str]) -> Stage2Result:
    """Allows read-only `git config --get*`/`--list`/`-l` without writes."""
    res = Stage2Result(positional=collect_positional_only(args),
                       mutates_head_or_refs=True)
    has_query = False
    saw_help = False
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            break
        if not tok.startswith("-") or tok == "-":
            idx += 1
            continue
        if tok.startswith("--"):
            if tok == "--help":
                saw_help = True
                idx += 1
            elif tok in CONFIG_QUERY_LONG_FLAGS:
                has_query = True
                idx += 1
            elif tok in _CONFIG_SAFE_BOOL_LONG_FLAGS:
                idx += 1
            elif "=" in tok and tok.split("=", 1)[0] in CONFIG_VALUE_LONG_FLAGS:
                idx += 1
            elif tok in CONFIG_VALUE_LONG_FLAGS and idx + 1 < len(args):
                idx += 2
            else:
                return res
            continue
        chars, step = tok[1:], 1
        for pos, ch in enumerate(chars):
            if ch == "f":
                val, step = consume_short_opt_value(chars, pos, args, idx)
                if val is None:
                    return res
                break
            if ch == "l":
                has_query = True
            elif ch == "h":
                saw_help = True
            elif ch != "z":
                return res
        idx += step
    if saw_help:
        res.is_help_or_query = True
        res.mutates_head_or_refs = False
    elif has_query:
        res.mutates_head_or_refs = False
    return res


def parse_remote_subcmd(args: Sequence[str]) -> Stage2Result:
    """Allows bare `git remote [-v|--verbose]` and `remote get-url` queries."""
    res = Stage2Result(positional=collect_positional_only(args),
                       mutates_head_or_refs=True)
    if is_standalone_help_args(args):
        res.is_help_or_query = True
        res.mutates_head_or_refs = False
        return res
    flags: list[str] = []
    for tok in args:
        if tok == "--":
            break
        if tok.startswith("-") and tok != "-":
            flags.append(tok)
    if not res.positional and all(f in ("-v", "--verbose") for f in flags):
        res.mutates_head_or_refs = False
    elif (len(res.positional) == 2 and res.positional[0] == "get-url" and
          all(f in ("--all", "--push", "-v", "--verbose") for f in flags)):
        res.mutates_head_or_refs = False
    return res


def parse_branch_subcmd(args: Sequence[str]) -> Stage2Result:
    """Allows read-only `git branch` (`--list`/`--show-current`/bare)."""
    res = Stage2Result(mutates_head_or_refs=True)
    idx = 0
    is_list = False
    is_show_current = False
    saw_help = False
    after_dd = False
    while idx < len(args):
        tok = args[idx]
        if after_dd or not tok.startswith("-") or tok == "-":
            res.positional.append(tok)
            idx += 1
        elif tok == "--":
            after_dd = True
            idx += 1
        elif tok == "--help":
            saw_help = True
            idx += 1
        elif tok == "--list":
            is_list = True
            idx += 1
        elif tok == "--show-current":
            is_show_current = True
            idx += 1
        elif (tok in _BRANCH_BARE_BOOL_FLAGS or
              tok in _BRANCH_INLINE_OPTARG_FLAGS):
            idx += 1
        elif "=" in tok and tok.split("=", 1)[0] in _BRANCH_EQ_VALUE_FLAGS:
            idx += 1
        elif tok in _BRANCH_OPT_ARG_FLAGS:
            take = idx + 1 < len(args) and not args[idx + 1].startswith("-")
            idx += 2 if take else 1
        elif tok in _BRANCH_REQ_VALUE_FLAGS:
            if idx + 1 >= len(args):
                return res
            idx += 2
        elif tok.startswith("-") and not tok.startswith("--"):
            for ch in tok[1:]:
                if ch == "h":
                    saw_help = True
                elif ch == "l":
                    is_list = True
                elif ch not in ("a", "i", "q", "r", "v"):
                    return res
            idx += 1
        else:
            return res
    if saw_help:
        res.is_help_or_query = True
        res.mutates_head_or_refs = False
    elif is_list or (not res.positional and (is_show_current or not after_dd)):
        res.mutates_head_or_refs = False
    return res
