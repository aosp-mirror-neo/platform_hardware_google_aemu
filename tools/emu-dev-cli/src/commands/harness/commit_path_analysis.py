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
"""Shell tilde expansion, env-taint provenance, and path resolution helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Final

from commands.harness.commit_var_mutations import (
    ARITH_ANY_ASSIGN_RE,
    DECL_BUILTINS,
    MUTATING_BUILTINS,
    MUTATING_HEADER_KINDS,
    arith_mutates_var,
    base_var_name,
    clears_env,
    extract_bracket_subscript,
    has_home_mutation,
    has_ifs_mutation,
    is_indirect_param_expansion,
    iter_bracket_subscripts,
    iter_command_fd_vars,
    iter_command_substitutions,
    segment_subscript_mutates_var,
    sub_mutates_any_var,
    test_v_mutates_var,
    wrapper_prefix_tokens,
)
from commands.harness.git_global_scan import (
    GitGlobalTokenScan,
    scan_git_global_tokens,
)
from commands.harness.upload_segment_checks import has_wrapper_chdir
from commands.harness.upload_sibling_policy import (
    is_absolute_path_literal,
    normalize_exe_base,
)
from core.git_argv import ParsedGitInvocation, parse_git_argv
from core.shell_lexer import (
    ParenRole,
    QuoteKind,
    ShellLexResult,
    ShellRedirect,
    ShellToken,
)
from core.shell_segments import LexScopeMap, ScannedShellSegment
from core.shell_wrappers import EnvOpKind, extract_token_assignment


@dataclass(frozen=True, slots=True)
class CommitEvalContext:
    """Shared command-level shell state threaded through segment evaluation."""

    segments: tuple[ScannedShellSegment, ...]
    cwd_states: tuple[tuple[str, bool], ...]
    lex_result: ShellLexResult
    scope_map: LexScopeMap
    base_cwd: str
    home_mutated: bool
    nested_compound_redirects: tuple[ShellRedirect, ...] = ()
    nested_has_lex_errors: bool = False
    has_explicit_cwd: bool = False


def strip_line_cont(raw: str) -> str:
    """Strips leading POSIX backslash-newline line continuations."""
    while raw.startswith("\\\n"):
        raw = raw[2:]
    return raw


def _raw_value_has_unquoted_tilde(raw_value: str) -> bool:
    """True iff an assignment value starts with an unquoted POSIX tilde."""
    cleaned = strip_line_cont(raw_value)
    if not cleaned.startswith("~"):
        return False
    idx, total = 1, len(cleaned)
    while idx < total:
        if cleaned.startswith("\\\n", idx):
            idx += 2
            continue
        ch = cleaned[idx]
        if ch in ("/", ":") or (os.name == "nt" and ch == "\\"):
            return True
        if ch in ("'", '"', "\\", "$", "`"):
            return False
        idx += 1
    return True


def assignment_has_unquoted_tilde(tok: ShellToken) -> bool:
    """Returns True if an assignment's raw value starts with unquoted `~`."""
    return _raw_value_has_unquoted_tilde(tok.assignment_value_raw or "")


def token_assignment_has_unquoted_tilde(tok: ShellToken, name: str) -> bool:
    """True iff `tok` is an unquoted `NAME=~...` assignment word."""
    first = tok.parts[0] if tok.parts else None
    return (first is not None and first.kind == QuoteKind.UNQUOTED and
            (first.literal_value or "").startswith(f"{name}=") and
            _raw_value_has_unquoted_tilde(tok.raw_text.partition("=")[2]))


def token_has_unquoted_tilde_prefix(tok: ShellToken) -> bool:
    """True iff `tok` carries an unquoted POSIX tilde-prefix before `/`."""
    if not tok.has_tilde_prefix or not tok.parts:
        return False
    first = tok.parts[0]
    if first.kind != QuoteKind.UNQUOTED or not first.literal_value:
        return False
    lit0 = first.literal_value
    if not lit0.startswith("~"):
        return False
    if "/" in lit0 or (os.name == "nt" and "\\" in lit0):
        return True
    return len(tok.parts) == 1


def expand_home_tilde_or_none(raw: str, home_mutated: bool) -> str | None:
    """Expands `~`/`~/...` unless `HOME` is mutated or unresolvable."""
    is_home = raw == "~" or raw.startswith("~/") or (os.name == "nt" and
                                                     raw.startswith("~\\"))
    if home_mutated or not is_home:
        return None
    expanded = os.path.expanduser(raw)
    if expanded == raw or expanded.startswith("~"):
        return None
    return expanded


def has_env_chdir(seg: ScannedShellSegment) -> bool:
    """Returns True when an `env` wrapper passes `-C` or `--chdir`."""
    return any(wrapper.wrapper == "env" and any(
        flag.startswith(("-C", "--chdir")) for flag in wrapper.flags)
               for wrapper in seg.wrappers)


def resolve_commit_path(
    raw_path: str,
    base_cwd: str,
    *,
    expand_tilde: bool,
    home_mutated: bool,
) -> Path | None:
    """Resolves a POSIX/Windows path (with optional `~/` expansion)."""
    resolved_raw = raw_path
    if expand_tilde and raw_path.startswith("~"):
        expanded = expand_home_tilde_or_none(raw_path, home_mutated)
        if expanded is None:
            return None
        resolved_raw = expanded
    try:
        path = (Path(resolved_raw) if is_absolute_path_literal(resolved_raw)
                else Path(base_cwd) / resolved_raw)
        return path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _in_enclosing_subshell(prev: ScannedShellSegment, seg: ScannedShellSegment,
                           lex_tokens: Sequence[ShellToken]) -> bool:
    if prev.subshell_depth == 0:
        return True
    if prev.depth != 0 or prev.source_span is None or seg.source_span is None:
        return False
    depth = prev.subshell_depth
    for tok in lex_tokens:
        if tok.start < prev.source_span.end:
            continue
        if tok.start >= seg.source_span.start:
            break
        depth += (1 if tok.paren_role == ParenRole.SUBSHELL_OPEN else
                  (-1 if tok.paren_role == ParenRole.SUBSHELL_CLOSE else 0))
        if depth < prev.subshell_depth:
            return False
    return True


def _builtin_has_func_flag(
    args: Sequence[ShellToken],
    *,
    is_decl: bool,
    allow_plus: bool = False,
) -> bool:
    """True when `unset`/`export`/`declare`/`typeset` targets functions."""
    flags = ("f", "F") if is_decl else ("f",)
    for tok in args:
        lit = tok.unquoted_literal_value
        if lit is None or lit == "--" or len(lit) <= 1:
            break
        if lit.startswith("-"):
            if any(ch in lit[1:] for ch in flags):
                return True
        elif not (allow_plus and lit.startswith("+")):
            break
    return False


def _self_env_tilde_status(seg: ScannedShellSegment,
                           env_key: str) -> bool | None:
    """Returns `seg`'s own override tilde status (`True`=unquoted), or `None`."""
    status: bool | None = None
    if seg.source_span is not None:
        for assign in seg.source_span.assignments:
            if base_var_name(assign.assignment_name) == env_key:
                status = assignment_has_unquoted_tilde(assign)
    if any(w.wrapper in ("env", "sudo") for w in seg.wrappers):
        for tok in wrapper_prefix_tokens(seg):
            op = extract_token_assignment(tok, allow_quoted_name=True)
            if op is not None and op.name == env_key and op.kind == EnvOpKind.SET:
                status = token_assignment_has_unquoted_tilde(tok, env_key)
    return status


def _segment_env_tilde_write(
    prev: ScannedShellSegment,
    env_key: str,
) -> tuple[str, bool] | None:
    """Returns `('set', is_unquoted)` or `('unset', False)` if `prev` mutates."""
    result: tuple[str, bool] | None = None
    if prev.is_assignment_only and prev.source_span is not None:
        for assign in prev.source_span.assignments:
            if base_var_name(assign.assignment_name) == env_key:
                result = ("set", assignment_has_unquoted_tilde(assign))
        return result
    if (prev.is_lookup_query or prev.wrapped_by_sudo or any(
            w.wrapper not in ("builtin", "command", "time")
            for w in prev.wrappers) or
            (prev.command_head is not None and
             prev.command_head.has_path_prefix)):
        return None
    exe = normalize_exe_base(prev.executable)
    if exe in DECL_BUILTINS:
        if exe == "local" and prev.enclosing_function is None:
            return None
        allow_plus = exe in ("declare", "local", "typeset")
        if _builtin_has_func_flag(prev.arg_tokens,
                                  is_decl=True,
                                  allow_plus=allow_plus):
            return None
        for tok in prev.arg_tokens:
            op = extract_token_assignment(tok, allow_quoted_name=True)
            if op is not None and op.name == env_key and op.kind == EnvOpKind.SET:
                unquoted = token_assignment_has_unquoted_tilde(tok, env_key)
                if exe == "readonly" and not unquoted:
                    continue
                result = ("set", unquoted)
        return result
    if exe == "unset":
        if _builtin_has_func_flag(prev.arg_tokens, is_decl=False):
            return None
        if any((t.unquoted_literal_value or "") == env_key
               for t in prev.arg_tokens):
            return ("unset", False)
    return None


def _direct_func_call_name(seg: ScannedShellSegment) -> str | None:
    """Returns case-preserving target name when not wrapped by command/builtin."""
    if not seg.executable or any(
            w.wrapper in ("command", "builtin") for w in seg.wrappers):
        return None
    return seg.argv[0] if seg.argv else seg.executable


def _mark_unquoted_func(fn: str, unquoted_funcs: set[str],
                        callers: dict[str, set[str]]) -> None:
    stack = [fn]
    while stack:
        cur = stack.pop()
        if cur not in unquoted_funcs:
            unquoted_funcs.add(cur)
            stack.extend(callers.get(cur, ()))


def _last_env_var_has_unquoted_tilde(env_key: str, seg_idx: int,
                                     seg: ScannedShellSegment,
                                     ctx: CommitEvalContext) -> bool:
    """True unless `env_key`'s active value is proven quoted in the active frame."""
    self_status = _self_env_tilde_status(seg, env_key)
    if self_status is not None:
        return self_status
    if seg.depth != 0 or seg.enclosing_function is not None:
        return True
    cond_cmds = ctx.scope_map.conditional_cmd_indices
    state: bool | None = None
    unquoted_funcs: set[str] = set()
    func_callers: dict[str, set[str]] = {}
    for prev_idx in range(seg_idx):
        prev = ctx.segments[prev_idx]
        if prev.depth != 0:
            continue
        call_name = _direct_func_call_name(prev)
        if prev.enclosing_function is not None and (
                prev.enclosing_function != seg.enclosing_function):
            enc_fn = prev.enclosing_function
            if call_name is not None:
                func_callers.setdefault(call_name, set()).add(enc_fn)
            if (_segment_env_tilde_write(prev, env_key) == ("set", True) or
                    call_name in unquoted_funcs):
                _mark_unquoted_func(enc_fn, unquoted_funcs, func_callers)
            continue
        if (prev.subshell_depth > seg.subshell_depth or prev.pipes_to_next or
                prev.piped_from_previous or not _in_enclosing_subshell(
                    prev, seg, ctx.lex_result.tokens)):
            continue
        if call_name in unquoted_funcs:
            state = True
            continue
        wr = _segment_env_tilde_write(prev, env_key)
        if wr is None:
            continue
        is_cond = (prev.separator_before == "||" or prev.in_case_arm or
                   (prev.source_span is not None and
                    prev.source_span.index in cond_cmds))
        kind, unquoted = wr
        if kind == "unset":
            if not is_cond:
                state = None
        elif unquoted:
            state = True
        elif not is_cond:
            state = False
    return True if state is None else state


def _tilde_reason(home_mutated: bool) -> str:
    if home_mutated:
        return "'HOME' was mutated earlier in the command"
    return "unsupported or unresolvable tilde prefix"


def reparse_git_invocation_for_segment(
    seg_idx: int,
    seg: ScannedShellSegment,
    ctx: CommitEvalContext,
    *,
    scan: GitGlobalTokenScan | None = None,
) -> tuple[ParsedGitInvocation | None, str | None]:
    """Applies Windows `cd /d` recovery and Bash `~/` expansion to `git`."""
    parsed = seg.parsed_git
    if parsed is None:
        return (None, "missing parsed git invocation.")
    is_dashed = normalize_exe_base(seg.executable).startswith("git-")
    active_scan = (scan if scan is not None else scan_git_global_tokens(
        seg.arg_tokens, is_dashed=is_dashed))
    need_reparse = seg.cwd_is_tainted and not ctx.cwd_states[seg_idx][1]
    eff_cwd = ctx.cwd_states[seg_idx][0] if need_reparse else seg.command_cwd
    if need_reparse and has_wrapper_chdir(seg):
        eff_gd = (active_scan.cli_git_dir if active_scan.cli_git_dir is not None
                  else seg.env_overrides.get("GIT_DIR"))
        has_abs_gd = bool(eff_gd and is_absolute_path_literal(eff_gd))
        if not active_scan.has_abs_dash_c and not has_abs_gd:
            return (None, "cannot verify 'git commit' target combining "
                    "'cd /d' with 'env -C'/'sudo -D' (missing absolute "
                    "repository flag); pass '-C <abs-path>' or run separately.")
    new_argv = list(seg.argv[1:])
    new_env = dict(seg.env_overrides)

    for env_key in ("GIT_DIR", "GIT_WORK_TREE"):
        env_val = new_env.get(env_key)
        if not env_val or not env_val.startswith("~"):
            continue
        if _last_env_var_has_unquoted_tilde(env_key, seg_idx, seg, ctx):
            expanded = expand_home_tilde_or_none(env_val, ctx.home_mutated)
            if expanded is None:
                return (None,
                        f"cannot safely resolve {env_key} tilde path "
                        f"'{env_val}' ({_tilde_reason(ctx.home_mutated)}); "
                        "pass an explicit absolute path instead.")
            new_env[env_key] = expanded
            need_reparse = True

    expanded_wt: str | None = None
    for flag, val_idx, val_tok in active_scan.dir_value_tokens:
        val_lit = val_tok.unquoted_literal_value or ""
        if token_has_unquoted_tilde_prefix(val_tok) and val_lit.startswith("~"):
            expanded = expand_home_tilde_or_none(val_lit, ctx.home_mutated)
            if expanded is None:
                return (None,
                        f"cannot expand repository path '{val_tok.raw_text}' "
                        f"({flag}: {_tilde_reason(ctx.home_mutated)}); "
                        "pass an explicit absolute path instead.")
            if val_idx < len(new_argv):
                new_argv[val_idx] = expanded
                need_reparse = True
            if flag == "--work-tree" and val_tok is active_scan.cli_work_tree_token:
                expanded_wt = expanded

    if ctx.cwd_states[seg_idx][1] and not active_scan.has_abs_dash_c:
        eff_wt = (expanded_wt if expanded_wt is not None else
                  (active_scan.cli_work_tree if active_scan.cli_work_tree
                   is not None else new_env.get("GIT_WORK_TREE")))
        if eff_wt is not None and not is_absolute_path_literal(eff_wt):
            return (None,
                    f"cannot verify relative '--work-tree' or 'GIT_WORK_TREE' "
                    f"'{eff_wt}' after a tainted directory change; pass an "
                    "explicit absolute path instead.")

    if not need_reparse:
        return (parsed, None)
    return (parse_git_argv(new_argv,
                           command_cwd=eff_cwd,
                           env_overrides=new_env,
                           argv0=seg.argv[0] if seg.argv else "git"), None)


__all__: Final[tuple[str, ...]] = (
    "ARITH_ANY_ASSIGN_RE",
    "CommitEvalContext",
    "DECL_BUILTINS",
    "MUTATING_BUILTINS",
    "MUTATING_HEADER_KINDS",
    "arith_mutates_var",
    "assignment_has_unquoted_tilde",
    "base_var_name",
    "clears_env",
    "expand_home_tilde_or_none",
    "extract_bracket_subscript",
    "has_env_chdir",
    "has_home_mutation",
    "has_ifs_mutation",
    "is_indirect_param_expansion",
    "iter_bracket_subscripts",
    "iter_command_fd_vars",
    "iter_command_substitutions",
    "reparse_git_invocation_for_segment",
    "resolve_commit_path",
    "segment_subscript_mutates_var",
    "strip_line_cont",
    "sub_mutates_any_var",
    "test_v_mutates_var",
    "token_assignment_has_unquoted_tilde",
    "token_has_unquoted_tilde_prefix",
    "wrapper_prefix_tokens",
)
