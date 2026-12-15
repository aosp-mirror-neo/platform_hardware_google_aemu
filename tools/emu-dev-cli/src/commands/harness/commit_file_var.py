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
"""Static top-level `-F $VAR` resolution helper for `commit_write_check.py`."""

from __future__ import annotations

from collections.abc import Sequence
import os
from typing import Final

from commands.harness.commit_flag_parser import (
    CommitFileArg,
    is_double_quoted_simple_var,
)
from commands.harness.commit_path_analysis import (
    MUTATING_BUILTINS,
    CommitEvalContext,
    assignment_has_unquoted_tilde,
    base_var_name,
    clears_env,
    expand_home_tilde_or_none,
    has_env_chdir,
    has_ifs_mutation,
    iter_command_substitutions,
    segment_subscript_mutates_var,
    strip_line_cont,
    sub_mutates_any_var,
    test_v_mutates_var,
    wrapper_prefix_tokens,
)
from commands.harness.upload_sibling_policy import (
    is_safe_printf_builtin,
    normalize_exe_base,
)
from core.shell_lexer import (
    ParenRole,
    QuoteKind,
    ShellToken,
    SubstitutionKind,
    TokenKind,
)
from core.shell_segments import ScannedShellSegment
from core.shell_wrappers import extract_token_assignment

_CONTROL_KEYWORDS: Final[frozenset[str]] = frozenset(
    "case coproc do done elif else esac fi for function if select then until "
    "while".split())

SHELL_DYNAMIC_VARS: Final[frozenset[str]] = frozenset({
    "BASH_REMATCH",
    "COPROC",
    "LINENO",
    "PIPESTATUS",
    "RANDOM",
    "SECONDS",
    "SRANDOM",
    "_",
})

_DYNAMIC_SUB_KINDS: Final[frozenset[SubstitutionKind]] = frozenset((
    SubstitutionKind.ARITHMETIC,
    SubstitutionKind.BACKTICK,
    SubstitutionKind.COMMAND,
    SubstitutionKind.PROCESS_IN,
    SubstitutionKind.PROCESS_OUT,
))

UNQUOTED_SPECIAL_CHARS: Final[str] = " \t\n*?["
_LITERAL_PATH_HINT: Final[str] = "Pass a literal file path to '-F' instead."


def token_norm_text(tok: ShellToken) -> str:
    """Returns token text with POSIX line continuations collapsed."""
    if tok.unquoted_literal_value is not None:
        return tok.unquoted_literal_value
    return tok.raw_text.replace("\\\n", "")


def assignment_has_colon_tilde(tok: ShellToken) -> bool:
    """Returns True when an unquoted part of an assignment contains `:~`."""
    return any(
        part.kind == QuoteKind.UNQUOTED and ":~" in (part.literal_value or "")
        for part in tok.parts)


def _assignment_safe_home_tilde(raw_value: str) -> bool:
    """Returns True only for strict unquoted `~` or `~/...` (or `~\\` on NT)."""
    cleaned = strip_line_cont(raw_value)
    if not cleaned.startswith("~"):
        return False
    rest = strip_line_cont(cleaned[1:])
    return (rest == "" or rest.startswith("/") or
            (os.name == "nt" and rest.startswith("\\")))


def _check_resolve_preconditions(
    var_name: str,
    raw: str,
    seg: ScannedShellSegment,
    ctx: CommitEvalContext,
) -> str | None:
    """Rejects dynamic shell contexts where `-F $VAR` cannot be proven safe."""
    if var_name in SHELL_DYNAMIC_VARS:
        return (f"cannot safely resolve shell-managed variable '-F {raw}'. "
                f"{_LITERAL_PATH_HINT}")
    if ctx.lex_result.has_errors or ctx.nested_has_lex_errors:
        return (f"cannot safely resolve '-F {raw}' with shell syntax/lex "
                f"errors. {_LITERAL_PATH_HINT}")
    if seg.depth or seg.subshell_depth or seg.brace_depth or seg.in_case_arm:
        return (f"cannot safely resolve '-F {raw}' in a nested shell or "
                f"compound block. {_LITERAL_PATH_HINT}")
    if seg.piped_from_previous or seg.pipes_to_next:
        return (f"cannot safely resolve '-F {raw}' inside a pipeline. "
                f"{_LITERAL_PATH_HINT}")
    if ctx.lex_result.function_headers:
        return (f"cannot safely resolve '-F {raw}' alongside shell function "
                f"definitions. {_LITERAL_PATH_HINT}")
    for tok in ctx.lex_result.tokens:
        if tok.fd_var_name == var_name:
            return (f"cannot resolve '-F {raw}' alongside auto-allocated fd "
                    f"variable '{{{var_name}}}'. {_LITERAL_PATH_HINT}")
        if tok.kind == TokenKind.OPERATOR and tok.operator == "&":
            return (f"cannot resolve '-F {raw}' alongside background control "
                    f"flow ('&'). {_LITERAL_PATH_HINT}")
        if tok.kind == TokenKind.RESERVED_WORD:
            kw = tok.unquoted_literal_value or tok.raw_text
            if kw in _CONTROL_KEYWORDS:
                return (f"cannot resolve '-F {raw}' alongside shell control "
                        f"flow keyword '{kw}'. {_LITERAL_PATH_HINT}")
    for sub in iter_command_substitutions(ctx.segments, ctx.lex_result,
                                          ctx.nested_compound_redirects):
        inner = sub.inner_text.replace("\\\n", "")
        if (sub.kind in _DYNAMIC_SUB_KINDS or sub_mutates_any_var(sub) or
                "=" in inner):
            return (f"cannot resolve '-F {raw}' alongside dynamic expansion. "
                    f"{_LITERAL_PATH_HINT}")
    return None


def _check_segment_hazard(
    other: ScannedShellSegment,
    var_name: str,
    raw: str,
) -> str | None:
    """Checks whether `other` introduces an unverifiable variable hazard."""
    exe = normalize_exe_base(other.executable)
    if other.exceeded_max_depth:
        return (f"cannot resolve '-F {raw}' because shell nesting depth "
                f"exceeded the safety limit. {_LITERAL_PATH_HINT}")
    if other.is_indirect_exec:
        return (f"cannot resolve '-F {raw}' alongside indirect execution. "
                f"{_LITERAL_PATH_HINT}")
    if other.is_compound_header:
        return (f"cannot resolve '-F {raw}' alongside compound header "
                f"'{other.raw_text.strip()}'. {_LITERAL_PATH_HINT}")
    if clears_env(other):
        return (f"cannot resolve '-F {raw}' alongside env-clearing wrapper "
                f"('env -i'/'env -u'/'exec -c'). {_LITERAL_PATH_HINT}")
    if exe in MUTATING_BUILTINS or (exe == "printf" and
                                    not is_safe_printf_builtin(other)[0]):
        return (f"cannot resolve '-F {raw}' alongside mutating shell builtin "
                f"'{exe}'. {_LITERAL_PATH_HINT}")
    if var_name in ("PWD", "OLDPWD", "HOME") and (exe in ("cd", "pushd", "popd")
                                                  or has_env_chdir(other)):
        return (f"cannot resolve '-F {raw}' after dir/HOME change. "
                f"{_LITERAL_PATH_HINT}")
    if any(w.wrapper in ("env", "sudo") for w in other.wrappers):
        for tok in wrapper_prefix_tokens(other):
            op = extract_token_assignment(tok, allow_quoted_name=True)
            if op is not None and base_var_name(op.name) == var_name:
                return (f"cannot resolve '-F {raw}' set via 'env'/'sudo' "
                        f"wrapper. {_LITERAL_PATH_HINT}")
    if (segment_subscript_mutates_var(other, var_name) or
            test_v_mutates_var(other, var_name)):
        return (f"variable '{var_name}' is reassigned or mutated. "
                f"{_LITERAL_PATH_HINT}")
    if "=" in other.raw_text and any(
            token_norm_text(tok).startswith(f"{var_name}[")
            for tok in other.tokens):
        return (f"variable '{var_name}' is reassigned or mutated. "
                f"{_LITERAL_PATH_HINT}")
    return None


def _collect_var_bindings(
    var_name: str,
    raw: str,
    seg_idx: int,
    ctx: CommitEvalContext,
) -> tuple[list[tuple[int, str, bool, str]], str | None]:
    """Scans segments for hazards and static top-level bindings of `var_name`."""
    bound: list[tuple[int, str, bool, str]] = []
    for idx, other in enumerate(ctx.segments):
        hazard = _check_segment_hazard(other, var_name, raw)
        if hazard is not None:
            return ([], hazard)
        if other.source_span is None:
            continue
        has_array_lit = any(t.paren_role == ParenRole.ARRAY_OPEN
                            for t in other.source_span.tokens)
        for assign in other.source_span.assignments:
            raw_name = (assign.assignment_name or "").replace("\\\n", "")
            if base_var_name(raw_name) != var_name:
                continue
            if (not other.is_assignment_only or idx >= seg_idx or other.depth or
                    other.subshell_depth or other.brace_depth or
                    other.in_case_arm or other.piped_from_previous or
                    other.pipes_to_next or other.separator_before == "||" or
                    "[" in raw_name or has_array_lit or
                    assign.assignment_append or
                    assign.assignment_value_literal is None or
                    assign.has_nul_byte or assign.unterminated or
                    assignment_has_colon_tilde(assign)):
                return ([], f"variable '{var_name}' is reassigned or mutated. "
                        f"{_LITERAL_PATH_HINT}")
            bound.append((idx, assign.assignment_value_literal,
                          assignment_has_unquoted_tilde(assign),
                          assign.assignment_value_raw or ""))
    return (bound, None)


def _resolve_bound_value(
    var_name: str,
    raw: str,
    is_quoted: bool,
    has_trailing: bool,
    seg_idx: int,
    bound: Sequence[tuple[int, str, bool, str]],
    ctx: CommitEvalContext,
) -> tuple[str | None, str | None]:
    """Resolves unique binding or env value, applying tilde and IFS rules."""
    if len(bound) > 1:
        return (None, f"variable '{var_name}' assignment is ambiguous "
                f"(assigned multiple times). {_LITERAL_PATH_HINT}")
    if bound:
        bound_idx, val, has_tilde, raw_val = bound[0]
        if any(ctx.segments[k].separator_before == "||"
               for k in range(bound_idx + 1, seg_idx + 1)):
            return (None, f"variable '{var_name}' assignment is ambiguous "
                    f"across '||' branch. {_LITERAL_PATH_HINT}")
        if (ctx.segments[bound_idx].separator_before == "&&" and
                any(ctx.segments[k].separator_before != "&&"
                    for k in range(bound_idx + 1, seg_idx + 1))):
            return (None, f"variable '{var_name}' assignment is ambiguous "
                    f"after '&&' guard. {_LITERAL_PATH_HINT}")
        if has_tilde:
            if not _assignment_safe_home_tilde(raw_val):
                return (None, f"cannot safely resolve '-F {raw}' tilde value "
                        f"(unsupported tilde prefix). {_LITERAL_PATH_HINT}")
            expanded = expand_home_tilde_or_none(val, ctx.home_mutated)
            if expanded is None:
                why = ("'HOME' was mutated" if ctx.home_mutated else
                       "home directory could not be resolved")
                return (None, f"cannot safely resolve '-F {raw}' tilde value "
                        f"({why}). {_LITERAL_PATH_HINT}")
            val = expanded
    else:
        val = os.environ.get(var_name)

    if val is None:
        if not is_quoted and has_trailing:
            return (None, f"unquoted unset '{raw}' would shift later operands. "
                    f"Quote as '\"${var_name}\"' or pass a literal path.")
        return (None, None)
    if not is_quoted and (not val or
                          any(ch in UNQUOTED_SPECIAL_CHARS for ch in val)):
        return (None, f"unquoted '-F {raw}' expands empty, spaced, or globbed. "
                f"Quote as '\"${var_name}\"' or pass a literal path.")
    return (val, None)


def resolve_file_var(
    var_name: str,
    file_arg: CommitFileArg,
    seg_idx: int,
    seg: ScannedShellSegment,
    ctx: CommitEvalContext,
) -> tuple[str | None, str | None]:
    """Resolves a single top-level static `$VAR` for `-F`, else `(None, err)`."""
    raw = file_arg.token.raw_text
    is_quoted = is_double_quoted_simple_var(file_arg.token)
    pre_err = _check_resolve_preconditions(var_name, raw, seg, ctx)
    if pre_err is not None:
        return (None, pre_err)
    bound, bind_err = _collect_var_bindings(var_name, raw, seg_idx, ctx)
    if bind_err is not None:
        return (None, bind_err)
    if not is_quoted and has_ifs_mutation(
            ctx.segments,
            ctx.lex_result,
            nested_compound_redirects=ctx.nested_compound_redirects):
        return (None,
                f"cannot resolve unquoted '-F {raw}' after IFS assignment. "
                f"Quote as '\"${var_name}\"' or pass a literal path.")
    return _resolve_bound_value(var_name, raw, is_quoted,
                                file_arg.has_trailing_tokens, seg_idx, bound,
                                ctx)


__all__: Final[tuple[str, ...]] = (
    "SHELL_DYNAMIC_VARS",
    "UNQUOTED_SPECIAL_CHARS",
    "assignment_has_colon_tilde",
    "resolve_file_var",
    "token_norm_text",
)
