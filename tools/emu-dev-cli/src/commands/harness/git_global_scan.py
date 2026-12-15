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
"""Pure zero-I/O `git(1)` pre-subcommand global-option scanner."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from commands.harness.upload_sibling_policy import (
    is_absolute_path_literal,
    token_has_word_expansion,
    token_is_dynamic,
)
from core.git_argv import (
    GIT_EARLY_EXIT_QUERY_FLAGS,
    GIT_GLOBAL_VALUE_FLAGS,
)
from core.shell_lexer import QuoteKind, ShellToken

__PURE_ZERO_IO__: Final[bool] = True


def _char_is_unquoted_in_token(tok: ShellToken, target_idx: int) -> bool:
    """True when character `target_idx` of `tok`'s literal came from unquoted text."""
    if not tok.parts:
        return not tok.is_quoted
    offset = 0
    for part in tok.parts:
        text = part.literal_value or ""
        end = offset + len(text)
        if offset <= target_idx < end:
            return part.kind == QuoteKind.UNQUOTED
        offset = end
    return False


def token_has_unquoted_attached_tilde(
    tok: ShellToken,
    prefixes: Sequence[str],
) -> bool:
    """True if `tok` has an unquoted `~` immediately after any `prefix`."""
    lit = tok.unquoted_literal_value or ""
    for prefix in prefixes:
        if len(lit) > len(prefix) and lit.startswith(prefix):
            if lit[len(prefix)] == "~" and _char_is_unquoted_in_token(
                    tok, len(prefix)):
                return True
    return False


@dataclass(frozen=True, slots=True)
class GitGlobalTokenScan:
    """Single-pass scan of `git(1)` pre-subcommand global `ShellToken`s."""

    subcommand: str | None = None
    subcommand_tokens: tuple[ShellToken, ...] = ()
    dynamic_error: str | None = None
    missing_operand_flag: str | None = None
    has_dir_flag: bool = False
    has_abs_dash_c: bool = False
    cli_git_dir: str | None = None
    cli_git_dir_token: ShellToken | None = None
    cli_work_tree: str | None = None
    cli_work_tree_token: ShellToken | None = None
    dir_value_tokens: tuple[tuple[str, int, ShellToken], ...] = ()
    dash_c_values: tuple[str, ...] = ()


def scan_git_global_tokens(
    arg_tokens: Sequence[ShellToken],
    *,
    is_dashed: bool = False,
) -> GitGlobalTokenScan:
    """Walks pre-subcommand `git` tokens once; fails closed on dynamic flags."""
    if is_dashed:
        return GitGlobalTokenScan(subcommand_tokens=tuple(arg_tokens))
    has_dir_flag = False
    has_abs_dash_c = False
    cli_git_dir: str | None = None
    cli_git_dir_tok: ShellToken | None = None
    cli_work_tree: str | None = None
    cli_work_tree_tok: ShellToken | None = None
    dir_vals: list[tuple[str, int, ShellToken]] = []
    dash_c_vals: list[str] = []

    def _snapshot(
        *,
        subcommand: str | None = None,
        subcommand_tokens: tuple[ShellToken, ...] = (),
        dynamic_error: str | None = None,
        missing_operand_flag: str | None = None,
        reset_flag: str | None = None,
    ) -> GitGlobalTokenScan:
        return GitGlobalTokenScan(
            subcommand=subcommand,
            subcommand_tokens=subcommand_tokens,
            dynamic_error=dynamic_error,
            missing_operand_flag=missing_operand_flag,
            has_dir_flag=has_dir_flag,
            has_abs_dash_c=has_abs_dash_c,
            cli_git_dir="" if reset_flag == "--git-dir" else cli_git_dir,
            cli_git_dir_token=(None if reset_flag == "--git-dir" else
                               cli_git_dir_tok),
            cli_work_tree=(""
                           if reset_flag == "--work-tree" else cli_work_tree),
            cli_work_tree_token=(None if reset_flag == "--work-tree" else
                                 cli_work_tree_tok),
            dir_value_tokens=tuple(dir_vals),
            dash_c_values=tuple(dash_c_vals),
        )

    idx = 0
    count = len(arg_tokens)
    while idx < count:
        tok = arg_tokens[idx]
        if token_has_word_expansion(tok):
            kind = ("Dynamic" if token_is_dynamic(tok) else
                    "Unquoted glob or brace")
            return _snapshot(
                dynamic_error=(f"{kind} expansion in git global option or "
                               f"subcommand {tok.raw_text!r} is prohibited."),)
        lit = tok.unquoted_literal_value or ""
        if lit in ("--", "-"):
            break
        if lit in GIT_EARLY_EXIT_QUERY_FLAGS or lit.startswith("--list-cmds="):
            break
        if not lit.startswith("-"):
            return _snapshot(
                subcommand=lit,
                subcommand_tokens=tuple(arg_tokens[idx + 1:]),
            )
        head, sep, eq_val = lit.partition("=")
        if head in ("-C", "--git-dir", "--work-tree") or lit.startswith("-C"):
            has_dir_flag = True
        if not sep and lit in GIT_GLOBAL_VALUE_FLAGS:
            if idx + 1 >= count:
                return _snapshot(missing_operand_flag=lit, reset_flag=lit)
            nxt = arg_tokens[idx + 1]
            if token_has_word_expansion(nxt):
                kind = ("Dynamic" if token_is_dynamic(nxt) else
                        "Unquoted glob or brace")
                return _snapshot(
                    dynamic_error=(f"{kind} expansion in operand for git "
                                   f"option {lit!r} ({nxt.raw_text!r}) is "
                                   "prohibited."),
                    reset_flag=lit,
                )
            if lit in ("-C", "--git-dir", "--work-tree"):
                dir_vals.append((lit, idx + 1, nxt))
            nxt_lit = nxt.unquoted_literal_value or ""
            if lit == "-C":
                dash_c_vals.append(nxt_lit)
                if nxt.has_tilde_prefix:
                    has_abs_dash_c = False
                elif is_absolute_path_literal(nxt_lit):
                    has_abs_dash_c = True
            elif lit == "--git-dir":
                cli_git_dir = nxt_lit
                cli_git_dir_tok = nxt
            elif lit == "--work-tree":
                cli_work_tree = nxt_lit
                cli_work_tree_tok = nxt
            idx += 2
            continue
        if lit.startswith("-C") and len(lit) > 2:
            c_val = lit[2:]
            dash_c_vals.append(c_val)
            if c_val.startswith("~"):
                has_abs_dash_c = False
            elif is_absolute_path_literal(c_val):
                has_abs_dash_c = True
        elif sep and head == "--git-dir":
            cli_git_dir = eq_val
            cli_git_dir_tok = None
        elif sep and head == "--work-tree":
            cli_work_tree = eq_val
            cli_work_tree_tok = None
        idx += 1
    return _snapshot()


__all__: Final[tuple[str, ...]] = (
    "GitGlobalTokenScan",
    "scan_git_global_tokens",
    "token_has_unquoted_attached_tilde",
)
