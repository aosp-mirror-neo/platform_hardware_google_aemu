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
"""Same-command write detection and `-F $VAR` facade for commit guardrails.

Checks whether any top-level redirection, compound block redirect, nested
`depth > 0` compound redirect collected by `SegmentWalker`, or GNU `tee`
invocation inside the same command line may overwrite the `-F`/`--file` commit
message file before `git` reads it.
"""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import re
from typing import Final

from commands.harness.commit_file_var import (
    SHELL_DYNAMIC_VARS,
    UNQUOTED_SPECIAL_CHARS,
    assignment_has_colon_tilde,
    resolve_file_var,
    token_norm_text,
)
from commands.harness.commit_flag_parser import (
    extract_simple_var_name,
    is_double_quoted_simple_var,
)
from commands.harness.commit_path_analysis import (
    MUTATING_BUILTINS,
    MUTATING_HEADER_KINDS,
    CommitEvalContext,
    assignment_has_unquoted_tilde,
    base_var_name,
    expand_home_tilde_or_none,
    has_ifs_mutation,
    iter_command_fd_vars,
    iter_command_substitutions,
    resolve_commit_path,
    segment_subscript_mutates_var,
    sub_mutates_any_var,
    test_v_mutates_var,
    token_assignment_has_unquoted_tilde,
    token_has_unquoted_tilde_prefix,
    wrapper_prefix_tokens,
)
from commands.harness.upload_segment_checks import has_wrapper_chdir
from commands.harness.upload_sibling_policy import (
    has_file_writing_redirect,
    has_unquoted_brace_expansion,
    is_absolute_path_literal,
    is_safe_printf_builtin,
    is_write_redirect,
    normalize_exe_base,
    token_is_dynamic,
)
from core.shell_lexer import (
    ParenRole,
    QuoteKind,
    ShellToken,
)
from core.shell_segments import ScannedShellSegment
from core.shell_wrappers import EnvOpKind, extract_token_assignment

_ARRAY_HEAD_RE: Final[re.Pattern[str]] = re.compile(
    r"\A([A-Za-z_][A-Za-z0-9_]*)\[")


def _record_wrapper_assignments(
    seg: ScannedShellSegment,
    has_array_lit: bool,
    ctx: CommitEvalContext,
    candidates: dict[str, list[str]],
    tainted: set[str],
) -> None:
    """Records `env`/`sudo` inline `NAME=VAL` overrides into `candidates`."""
    if not any(w.wrapper in ("env", "sudo") for w in seg.wrappers):
        return
    for tok in wrapper_prefix_tokens(seg):
        op = extract_token_assignment(tok, allow_quoted_name=True)
        if op is None or not op.name:
            continue
        base_name = base_var_name(op.name)
        first = tok.parts[0] if tok.parts else None
        is_unquoted_lhs = (first is not None and
                           first.kind == QuoteKind.UNQUOTED and
                           (first.literal_value or "").startswith(
                               f"{op.name}="))
        if ("[" in op.name or has_array_lit or op.is_dynamic or
                op.value is None or op.kind == EnvOpKind.APPEND or
                (is_unquoted_lhs and assignment_has_colon_tilde(tok))):
            tainted.add(base_name)
            continue
        if token_assignment_has_unquoted_tilde(tok, op.name):
            expanded = expand_home_tilde_or_none(op.value, ctx.home_mutated)
            if expanded is None:
                tainted.add(base_name)
            else:
                bucket = candidates.setdefault(base_name, [])
                bucket.append(expanded)
                bucket.append(op.value)
            continue
        candidates.setdefault(base_name, []).append(op.value)


def _collect_var_candidates(
    ctx: CommitEvalContext,) -> tuple[dict[str, list[str]], set[str], bool]:
    """Collects static candidate values, tainted vars, and global-mut flag."""
    candidates: dict[str, list[str]] = {}
    tainted: set[str] = {
        base_var_name(fv) for fv in iter_command_fd_vars(
            ctx.segments, ctx.lex_result, ctx.nested_compound_redirects)
    }
    global_mut = any(
        sub_mutates_any_var(sub) for sub in iter_command_substitutions(
            ctx.segments, ctx.lex_result, ctx.nested_compound_redirects))
    for seg in ctx.segments:
        exe = normalize_exe_base(seg.executable)
        if (exe in MUTATING_BUILTINS or "coproc" in seg.prefix_keywords or
            (exe == "printf" and not is_safe_printf_builtin(seg)[0])):
            global_mut = True
        if seg.is_compound_header and seg.header_kind in MUTATING_HEADER_KINDS:
            global_mut = True
        if segment_subscript_mutates_var(seg) or test_v_mutates_var(seg):
            global_mut = True
        has_array_lit = False
        if seg.source_span is not None:
            has_array_lit = any(t.paren_role == ParenRole.ARRAY_OPEN
                                for t in seg.source_span.tokens)
            for assign in seg.source_span.assignments:
                name = assign.assignment_name
                if not name:
                    continue
                base_name = base_var_name(name)
                if ("[" in name or has_array_lit or assign.assignment_append or
                        assign.unterminated or assign.has_nul_byte or
                        assign.assignment_value_literal is None or
                        assignment_has_unquoted_tilde(assign) or
                        assignment_has_colon_tilde(assign)):
                    tainted.add(base_name)
                else:
                    candidates.setdefault(base_name, []).append(
                        assign.assignment_value_literal)
        if "=" in seg.raw_text:
            for tok in seg.tokens:
                arr_m = _ARRAY_HEAD_RE.match(token_norm_text(tok))
                if arr_m is not None:
                    tainted.add(arr_m.group(1))
        _record_wrapper_assignments(seg, has_array_lit, ctx, candidates,
                                    tainted)
    return (candidates, tainted, global_mut)


def _redirect_cwd_state(
    idx: int,
    seg: ScannedShellSegment,
    ctx: CommitEvalContext,
) -> tuple[str, bool]:
    """Marks cwd tainted when `env -C` / `sudo -D` moved post-exec cwd."""
    cwd, tainted = ctx.cwd_states[idx]
    return (cwd, True) if has_wrapper_chdir(seg) else (cwd, tainted)


def _collect_tee_writes(
    arg_tokens: Sequence[ShellToken],
    seg_cwd: str,
    seg_taint: bool,
) -> list[tuple[ShellToken | None, str, bool]]:
    """Extracts potential `tee` output tokens without skipping dynamic opts."""
    writes: list[tuple[ShellToken | None, str, bool]] = []
    after_dd = False
    for arg_tok in arg_tokens:
        if after_dd:
            writes.append((arg_tok, seg_cwd, seg_taint))
            continue
        is_expandable = (token_is_dynamic(arg_tok) or
                         arg_tok.has_unquoted_glob or
                         has_unquoted_brace_expansion(arg_tok))
        if is_expandable:
            writes.append((arg_tok, seg_cwd, seg_taint))
            after_dd = True
            continue
        lit = arg_tok.unquoted_literal_value or ""
        if lit == "--":
            after_dd = True
        elif lit.startswith("-") and lit != "-":
            continue
        else:
            writes.append((arg_tok, seg_cwd, seg_taint))
    return writes


def _collect_write_tokens(
    ctx: CommitEvalContext,
) -> list[tuple[ShellToken | None, str, bool]] | None:
    """Returns write-target `(token, cwd, tainted)` pairs, or `None` to deny."""
    if (ctx.nested_has_lex_errors or
            has_file_writing_redirect(ctx.nested_compound_redirects)):
        return None
    span_to_cwd = {
        seg.source_span.index: _redirect_cwd_state(i, seg, ctx)
        for i, seg in enumerate(ctx.segments)
        if seg.depth == 0 and seg.source_span is not None
    }
    writes: list[tuple[ShellToken | None, str, bool]] = []
    for cr in ctx.lex_result.compound_redirects:
        if not is_write_redirect(cr):
            continue
        entry_idx = ctx.scope_map.redirect_block_entry_cmd.get(id(cr))
        cr_cwd, cr_taint = (span_to_cwd[entry_idx] if entry_idx is not None and
                            entry_idx in span_to_cwd else (ctx.base_cwd, True))
        writes.append((cr.target_token, cr_cwd, cr_taint))

    for i, seg in enumerate(ctx.segments):
        if seg.is_indirect_exec or seg.exceeded_max_depth or (
                seg.depth > 0 and seg.has_lex_errors):
            return None
        seg_cwd, seg_taint = ctx.cwd_states[i]
        redir_cwd, redir_taint = _redirect_cwd_state(i, seg, ctx)
        writes.extend((redir.target_token, redir_cwd, redir_taint)
                      for redir in seg.redirects if is_write_redirect(redir))
        if normalize_exe_base(seg.executable) == "tee":
            writes.extend(_collect_tee_writes(seg.arg_tokens, seg_cwd,
                                              seg_taint))
    return writes


def is_written_by_command(target: Path, ctx: CommitEvalContext) -> bool:
    """Returns True if any redirect or `tee` in the command may write `target`."""
    candidates, tainted_vars, global_mut = _collect_var_candidates(ctx)
    writes = _collect_write_tokens(ctx)
    if writes is None:
        return True
    ifs_mutated = has_ifs_mutation(
        ctx.segments,
        ctx.lex_result,
        nested_compound_redirects=ctx.nested_compound_redirects,
    )
    for tok, write_cwd, tainted in writes:
        if tok is None or tok.unterminated or tok.has_nul_byte:
            return True
        if not token_is_dynamic(tok):
            lit = tok.unquoted_literal_value or ""
            if lit == "/dev/null":
                continue
            if tok.has_unquoted_glob or has_unquoted_brace_expansion(tok):
                return True
            expand_tilde = token_has_unquoted_tilde_prefix(tok)
            if (tainted and not is_absolute_path_literal(lit)) or (
                    resolve_commit_path(lit,
                                        write_cwd,
                                        expand_tilde=expand_tilde,
                                        home_mutated=ctx.home_mutated) in
                    (None, target)):
                return True
            continue
        var_name = extract_simple_var_name(tok)
        if (var_name is None or var_name in SHELL_DYNAMIC_VARS or
                global_mut or var_name in tainted_vars):
            return True
        is_quoted = is_double_quoted_simple_var(tok)
        if ifs_mutated and not is_quoted:
            return True
        vals = list(candidates.get(var_name, ()))
        env_val = os.environ.get(var_name)
        if env_val is not None and env_val not in vals:
            vals.append(env_val)
        if not is_quoted and any(
                not val or any(ch in UNQUOTED_SPECIAL_CHARS for ch in val)
                for val in vals):
            return True
        if not vals or any(val != "/dev/null" and (
            (tainted and not is_absolute_path_literal(val)) or
            resolve_commit_path(val,
                                write_cwd,
                                expand_tilde=False,
                                home_mutated=ctx.home_mutated) in
            (None, target)) for val in vals):
            return True
    return False


__all__: Final[tuple[str, ...]] = (
    "has_unquoted_brace_expansion",
    "is_written_by_command",
    "resolve_file_var",
)
