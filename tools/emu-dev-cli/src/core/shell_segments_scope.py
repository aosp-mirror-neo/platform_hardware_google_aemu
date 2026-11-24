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
"""Pure zero-I/O compound-block scope mapper for `core.shell_segments`.

Builds an O(N) mapping from matched compound constructs (`{ ... }`, `( ... )`,
`if ... fi`, `for`/`select`/`while`/`until ... done`, `case ... esac`) using
`core.shell_lexer` tokens alone so `core.shell_segments` can:
  1. Route compound-command stdin redirects (`{ bash; } <<'EOF'`, `(sh) <<<`,
     `if ...; then bash; fi <<'EOF'`, `case ... esac <<<`) to enclosed commands.
  2. Emit substitutions inside compound redirects and `case` arm patterns at
     their true syntactic offset against the live frame state.
  3. Identify commands inside conditional compound bodies (`then`/`elif`/
     `else`/`do`/`case` arm) for monotonic branch taint/env joins.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from core.git_argv import (
    ParsedGitInvocation,
    ParsedRepoInvocation,
    parse_git_argv,
    parse_repo_argv,
)
from core.shell_lexer import (
    CaseArm,
    HeredocRedirect,
    ParenRole,
    ShellCommandSpan,
    ShellLexResult,
    ShellRedirect,
    ShellToken,
    TokenKind,
)
from core.shell_segments_interp import FILE_STDIN_OPS, is_stdin_fd
from core.shell_segments_state import FuncSideEffects, ShellFrameState
from core.shell_segments_types import IN_PROCESS_WRAPPER_NAMES
from core.shell_wrappers import WrapperUnwrapResult

__PURE_ZERO_IO__: Final[bool] = True

_STDIN_REDIRECT_OPS: Final[frozenset[str]] = FILE_STDIN_OPS | frozenset({
    "<<",
    "<<-",
    "<<<",
})
_LOOP_OPENERS: Final[frozenset[str]] = frozenset({
    "for",
    "select",
    "until",
    "while",
})


@dataclass(frozen=True, slots=True)
class CompoundBlock:
    """One matched compound construct span `[open_start, close_end)`."""

    kind: str
    open_start: int
    close_end: int


@dataclass(frozen=True)
class LexScopeMap:
    """Precomputed per-lex compound redirect, branch, and schedule tables."""

    cmd_stdin_redirects: Mapping[int, tuple[ShellRedirect, ...]]
    conditional_cmd_indices: frozenset[int]
    redirects_after_cmd: Mapping[int, tuple[ShellRedirect, ...]]
    redirect_block_entry_cmd: Mapping[int, int]
    orphan_heredocs_after_cmd: Mapping[int, tuple[HeredocRedirect, ...]]
    arms_before_cmd: Mapping[int, tuple[CaseArm, ...]]
    trailing_arms: tuple[CaseArm, ...]


def _is_stdin_redirect(redir: ShellRedirect) -> bool:
    return redir.operator in _STDIN_REDIRECT_OPS and is_stdin_fd(
        redir.fd, redir.fd_is_var)


def _scan_compound_blocks(
    tokens: Sequence[ShellToken],
) -> tuple[list[CompoundBlock], list[tuple[int, int]]]:
    """Matches compound blocks and conditional branch spans from lex tokens."""
    blocks: list[CompoundBlock] = []
    cond_ranges: list[tuple[int, int]] = []
    # Stack entries: `(kind, open_start, branch_start_or_none)`.
    stack: list[list[object]] = []

    def _pop_kind(expected: str) -> tuple[int, int | None] | None:
        for i in range(len(stack) - 1, -1, -1):
            if stack[i][0] == expected:
                entry = stack.pop(i)
                open_s = entry[1]
                branch_s = entry[2]
                assert isinstance(open_s, int)
                return (open_s, branch_s if isinstance(branch_s, int) else None)
        return None

    prev_and_or = False
    n_tokens = len(tokens)
    for t_idx, tok in enumerate(tokens):
        if tok.kind == TokenKind.RESERVED_WORD:
            raw = tok.raw_text
            if raw == "{":
                cond_start = tok.start if prev_and_or else None
                stack.append(["brace", tok.start, cond_start])
            elif raw == "}":
                hit = _pop_kind("brace")
                if hit is not None:
                    blocks.append(CompoundBlock("brace", hit[0], tok.end))
                    if hit[1] is not None:
                        cond_ranges.append((hit[1], tok.end))
            elif raw == "if":
                cond_start = tok.start if prev_and_or else None
                stack.append(["if", tok.start, cond_start])
            elif raw in ("then", "elif", "else"):
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i][0] == "if":
                        if stack[i][2] is None:
                            stack[i][2] = tok.start
                        break
            elif raw == "fi":
                hit = _pop_kind("if")
                if hit is not None:
                    blocks.append(CompoundBlock("if", hit[0], tok.end))
                    if hit[1] is not None:
                        cond_ranges.append((hit[1], tok.end))
            elif raw in _LOOP_OPENERS:
                cond_start = tok.start if prev_and_or else None
                stack.append(["loop", tok.start, cond_start])
            elif raw == "do":
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i][0] == "loop":
                        if stack[i][2] is None:
                            stack[i][2] = tok.start
                        break
            elif raw == "done":
                hit = _pop_kind("loop")
                if hit is not None:
                    blocks.append(CompoundBlock("loop", hit[0], tok.end))
                    if hit[1] is not None:
                        cond_ranges.append((hit[1], tok.end))
            elif raw == "case":
                stack.append(["case", tok.start, None])
            elif raw == "esac":
                hit = _pop_kind("case")
                if hit is not None:
                    blocks.append(CompoundBlock("case", hit[0], tok.end))
            elif raw == "[[":
                stack.append(["cond", tok.start, None])
            elif raw == "]]":
                hit = _pop_kind("cond")
                if hit is not None:
                    blocks.append(CompoundBlock("cond", hit[0], tok.end))
            prev_and_or = False
        elif tok.paren_role == ParenRole.SUBSHELL_OPEN:
            stack.append(["subshell", tok.start, None])
            prev_and_or = False
        elif tok.paren_role == ParenRole.SUBSHELL_CLOSE:
            hit = _pop_kind("subshell")
            if hit is not None:
                blocks.append(CompoundBlock("subshell", hit[0], tok.end))
            prev_and_or = False
        elif tok.paren_role == ParenRole.ARITH_OPEN:
            if (t_idx == 0 or
                    tokens[t_idx - 1].paren_role != ParenRole.ARITH_OPEN):
                stack.append(["arith", tok.start, None])
            prev_and_or = False
        elif tok.paren_role == ParenRole.ARITH_CLOSE:
            if (t_idx + 1 >= n_tokens or
                    tokens[t_idx + 1].paren_role != ParenRole.ARITH_CLOSE):
                hit = _pop_kind("arith")
                if hit is not None:
                    blocks.append(CompoundBlock("arith", hit[0], tok.end))
            prev_and_or = False
        else:
            prev_and_or = (tok.kind == TokenKind.OPERATOR and
                           tok.raw_text in ("&&", "||"))

    # Conservatively close truncated `if`/`loop` branches to end of tokens.
    tail_end = tokens[-1].end if tokens else 0
    for entry in stack:
        branch_s = entry[2]
        if isinstance(branch_s, int):
            cond_ranges.append((branch_s, tail_end + 1))

    return (blocks, cond_ranges)


def _owner_block_for_redirect(
    redir: ShellRedirect,
    blocks_by_close: Sequence[CompoundBlock],
) -> CompoundBlock | None:
    """Finds the compound block whose closer directly precedes `redir.start`."""
    best: CompoundBlock | None = None
    for blk in blocks_by_close:
        if blk.close_end <= redir.start:
            best = blk
        else:
            break
    return best


def _last_cmd_before(cmd_starts: Sequence[tuple[int, int]], offset: int) -> int:
    """Returns index of the last command with `start < offset`, else `-1`."""
    slot = -1
    for c_idx, c_start in cmd_starts:
        if c_start < offset:
            slot = c_idx
        else:
            break
    return slot


def build_lex_scope_map(lex_res: ShellLexResult) -> LexScopeMap:
    """Builds compound redirect attachment and position-aware schedules."""
    commands = lex_res.commands
    blocks, cond_ranges = _scan_compound_blocks(lex_res.tokens)
    blocks_by_close = sorted(blocks, key=lambda b: (b.close_end, -b.open_start))
    cmd_starts = [(c.index, c.start) for c in commands]

    # Conditional command indices (`then`/`elif`/`else`/`do` and `case` arms).
    cond_cmds: set[int] = set()
    for cmd in commands:
        if cmd.in_case_arm:
            cond_cmds.add(cmd.index)
            continue
        for r_start, r_end in cond_ranges:
            if r_start <= cmd.start < r_end:
                cond_cmds.add(cmd.index)
                break

    # Attribute each `compound_redirect` to its owning block & slot schedule.
    stdin_by_cmd: dict[int, list[tuple[int, ShellRedirect]]] = {}
    after_cmd_redirs: dict[int, list[ShellRedirect]] = {}
    redir_entry_cmd: dict[int, int] = {}
    seen_heredoc_starts: set[int] = set()

    for cr in lex_res.compound_redirects:
        if cr.heredoc is not None:
            seen_heredoc_starts.add(cr.heredoc.operator_start)
        after_slot = _last_cmd_before(cmd_starts, cr.start)
        after_cmd_redirs.setdefault(after_slot, []).append(cr)

        owner = _owner_block_for_redirect(cr, blocks_by_close)
        if owner is None:
            continue
        first_inside: int | None = None
        is_stdin = _is_stdin_redirect(cr)
        block_span_len = owner.close_end - owner.open_start
        for cmd in commands:
            if owner.open_start <= cmd.start and cmd.end <= owner.close_end:
                if first_inside is None:
                    first_inside = cmd.index
                if is_stdin:
                    # Outermost-first (`-block_span_len`) so inner wins.
                    stdin_by_cmd.setdefault(cmd.index, []).append(
                        (-block_span_len, cr))
        if first_inside is not None:
            redir_entry_cmd[id(cr)] = first_inside

    frozen_stdin: dict[int, tuple[ShellRedirect, ...]] = {}
    for c_idx, tagged in stdin_by_cmd.items():
        tagged.sort(key=lambda item: (item[0], item[1].start))
        frozen_stdin[c_idx] = tuple(r for _, r in tagged)

    # Schedule orphan compound heredocs (not already attached to `cr.heredoc`).
    orphan_hdocs: dict[int, list[HeredocRedirect]] = {}
    for hdoc in lex_res.heredocs:
        if (hdoc.command_index == -1 and
                hdoc.operator_start not in seen_heredoc_starts and
                not hdoc.delimiter_quoted):
            slot = _last_cmd_before(cmd_starts, hdoc.operator_start)
            orphan_hdocs.setdefault(slot, []).append(hdoc)

    # Schedule `case` arm pattern expansions right before the next command span.
    arms_before: dict[int, list[CaseArm]] = {}
    trailing_arms: list[CaseArm] = []
    for arm in lex_res.case_arms:
        target_idx: int | None = None
        for c_idx, c_start in cmd_starts:
            if c_start >= arm.start:
                target_idx = c_idx
                break
        if target_idx is not None:
            arms_before.setdefault(target_idx, []).append(arm)
        else:
            trailing_arms.append(arm)

    return LexScopeMap(
        cmd_stdin_redirects=MappingProxyType(frozen_stdin),
        conditional_cmd_indices=frozenset(cond_cmds),
        redirects_after_cmd=MappingProxyType({
            k: tuple(v) for k, v in after_cmd_redirs.items()
        }),
        redirect_block_entry_cmd=MappingProxyType(redir_entry_cmd),
        orphan_heredocs_after_cmd=MappingProxyType({
            k: tuple(v) for k, v in orphan_hdocs.items()
        }),
        arms_before_cmd=MappingProxyType({
            k: tuple(v) for k, v in arms_before.items()
        }),
        trailing_arms=tuple(trailing_arms),
    )


def parse_git_or_repo(
    exe: str | None,
    unwrap: WrapperUnwrapResult,
    cmd_frame: ShellFrameState,
) -> tuple[ParsedGitInvocation | None, ParsedRepoInvocation | None]:
    """Attaches `ParsedGitInvocation` / `ParsedRepoInvocation` if matching."""
    if exe is None or unwrap.is_lookup_query:
        return (None, None)
    low = exe.lower()
    if low == "git" or (low.startswith("git-") and len(low) > 4):
        hint = low if low.startswith("git-") else "git"
        git_inv = parse_git_argv(
            unwrap.argv[1:],
            command_cwd=cmd_frame.cwd,
            env_overrides=cmd_frame.git_env_subset(),
            argv0=hint,
        )
        return (git_inv, None)
    if low == "repo":
        return (None, parse_repo_argv(unwrap.argv[1:],
                                      command_cwd=cmd_frame.cwd))
    return (None, None)


def _maybe_unset_function(
    unwrap: WrapperUnwrapResult,
    func_summaries: dict[str, FuncSideEffects],
    *,
    conditional: bool,
) -> None:
    """Drops a function summary on unconditional `unset -f <name>`."""
    if conditional:
        return
    is_func = False
    idx = 0
    args = unwrap.arg_tokens
    while idx < len(args):
        lit = args[idx].unquoted_literal_value
        if lit is None or lit == "--" or not lit.startswith("-") or lit == "-":
            if lit == "--":
                idx += 1
            break
        if "f" in lit[1:]:
            is_func = True
        idx += 1
    if not is_func:
        return
    for tok in args[idx:]:
        if tok.unquoted_literal_value is not None:
            func_summaries.pop(tok.unquoted_literal_value, None)


def apply_frame_mutation(
    span: ShellCommandSpan,
    frame: ShellFrameState,
    unwrap: WrapperUnwrapResult,
    func_summaries: dict[str, FuncSideEffects],
    *,
    conditional: bool,
) -> None:
    """Applies persistent shell mutations (`cd`/`pushd`/`popd`/`export`)."""
    if span.pipes_to_next or span.piped_from_previous:
        return
    if span.is_assignment_only:
        frame.apply_env_ops(unwrap.env_ops, conditional=conditional)
        return
    if unwrap.is_lookup_query or unwrap.wrapped_by_sudo:
        return
    if not all(w.wrapper in IN_PROCESS_WRAPPER_NAMES for w in unwrap.wrappers):
        return
    head = unwrap.canonical_command_name
    if head == "cd":
        frame.apply_cd_builtin(unwrap.arg_tokens, conditional=conditional)
    elif head == "pushd":
        frame.apply_pushd_builtin(unwrap.arg_tokens, conditional=conditional)
    elif head == "popd":
        frame.apply_popd_builtin(unwrap.arg_tokens, conditional=conditional)
    elif head == "export":
        frame.apply_export_builtin(unwrap.arg_tokens, conditional=conditional)
    elif head == "unset":
        _maybe_unset_function(unwrap, func_summaries, conditional=conditional)
        frame.apply_unset_builtin(unwrap.arg_tokens, conditional=conditional)
    elif head in ("declare", "typeset"):
        frame.apply_declare_builtin(unwrap.arg_tokens, conditional=conditional)
    elif (head is not None and unwrap.command_head is not None and
          not unwrap.command_head.has_path_prefix and
          not any(w.wrapper in ("command", "builtin")
                  for w in unwrap.wrappers)):
        fx = func_summaries.get(head)
        if fx is not None:
            frame.apply_func_effects(fx, conditional=conditional)
