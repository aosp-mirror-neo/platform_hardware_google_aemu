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
"""Pure zero-I/O shell variable-mutation scanners for commit guardrails.

Internal helper module backing `commands.harness.commit_path_analysis`.
Detects `HOME`/`IFS`/general variable mutations across declarations, `trap`,
`printf -v`, `{var}` auto-allocated fd redirects, `coproc`, arithmetic
expressions (including nested `[...]` subscripts, `\\<nl>` continuations,
and indirect `$` targets), parameter expansions, `[[ ... ]]` conditional
arithmetic, and `for`/`select` headers.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Final

from commands.harness.commit_var_arith import (
    ARITH_ANY_ASSIGN_RE,
    arith_mutates_var,
    base_var_name,
    extract_bracket_subscript,
    is_indirect_param_expansion,
    iter_bracket_subscripts,
    split_decl_lhs,
    sub_mutates_any_var,
    sub_mutates_var,
    subscripts_mutate,
)
from commands.harness.upload_sibling_policy import (
    has_unquoted_brace_expansion, is_safe_printf_builtin, normalize_exe_base,
    token_is_dynamic)
from core.shell_lexer import (CommandHeaderKind, ParenRole, QuoteKind,
                              ShellLexResult, ShellRedirect, ShellToken,
                              SubstitutionKind, SubstitutionSpan)
from core.shell_segments import ScannedShellSegment
from core.shell_wrappers import extract_token_assignment

__PURE_ZERO_IO__: Final[bool] = True

DECL_BUILTINS: Final[frozenset[str]] = frozenset(
    {"declare", "export", "local", "readonly", "typeset"})

MUTATING_BUILTINS: Final[frozenset[str]] = (DECL_BUILTINS | frozenset(
    ". eval getopts let mapfile read readarray set source trap unset".split()))

MUTATING_HEADER_KINDS: Final[frozenset[CommandHeaderKind]] = frozenset(
    (CommandHeaderKind.ARITH_CMD, CommandHeaderKind.COND, CommandHeaderKind.FOR,
     CommandHeaderKind.FOR_ARITH, CommandHeaderKind.SELECT))

_COND_ARITH_OPS: Final[frozenset[str]] = frozenset(
    {"-eq", "-ge", "-gt", "-le", "-lt", "-ne", "-v"})


def clears_env(seg: ScannedShellSegment) -> bool:
    """Returns True when an `env`/`exec` wrapper clears or unsets env vars."""
    for wrapper in seg.wrappers:
        if wrapper.wrapper == "exec" and "-c" in wrapper.flags:
            return True
        if wrapper.wrapper == "env" and any(
                flag in ("-i", "--ignore-environment",
                         "-") or flag.startswith(("-u", "--unset"))
                for flag in wrapper.flags):
            return True
    return False


def wrapper_prefix_tokens(seg: ScannedShellSegment) -> tuple[ShellToken, ...]:
    """Returns tokens preceding `command_head` (all tokens if head is None)."""
    if seg.command_head is None:
        return seg.tokens
    return seg.tokens[:max(0, len(seg.tokens) - len(seg.arg_tokens) - 1)]


def _iter_all_substitutions(
    spans: Sequence[SubstitutionSpan],) -> Iterator[SubstitutionSpan]:
    """Yields every `SubstitutionSpan` recursively, including nested children."""
    for sub in spans:
        yield sub
        if sub.children:
            yield from _iter_all_substitutions(sub.children)


def iter_command_substitutions(
    segments: Sequence[ScannedShellSegment],
    lex_result: ShellLexResult,
    nested_compound_redirects: Sequence[ShellRedirect] = (),
) -> Iterator[SubstitutionSpan]:
    """Yields top-level, nested compound-redirect, and `depth > 0` spans."""
    yield from _iter_all_substitutions(lex_result.substitutions)
    for redir in nested_compound_redirects:
        if redir.heredoc is not None and not redir.heredoc.delimiter_quoted:
            yield from _iter_all_substitutions(redir.heredoc.substitutions)
        if redir.herestring is not None:
            yield from _iter_all_substitutions(redir.herestring.substitutions)
        if redir.target_token is not None:
            yield from _iter_all_substitutions(redir.target_token.substitutions)
    for seg in segments:
        if seg.depth > 0 and seg.source_span is not None:
            yield from _iter_all_substitutions(
                seg.source_span.all_substitutions)


def iter_command_fd_vars(
        segments: Sequence[ScannedShellSegment],
        lex_result: ShellLexResult,
        nested_compound_redirects: Sequence[ShellRedirect] = (),
) -> Iterator[str]:
    """Yields `{var}` auto-allocated FD variable names across lex depths."""
    yield from (t.fd_var_name for t in lex_result.tokens if t.fd_var_name)
    for redir in nested_compound_redirects:
        if redir.fd_is_var and redir.fd:
            yield redir.fd.strip("{}")
    for seg in segments:
        if seg.depth > 0 and seg.source_span is not None:
            yield from (
                t.fd_var_name for t in seg.source_span.tokens if t.fd_var_name)


def _tok_text(tok: ShellToken) -> str:
    """Returns token text with POSIX line continuations collapsed."""
    raw = tok.unquoted_literal_value
    return (raw if raw is not None else tok.raw_text).replace("\\\n", "")


def _decl_or_unset_targets_var(seg: ScannedShellSegment, exe: str,
                               var_name: str) -> bool:
    """Returns True when a declaration/`unset` builtin may mutate `var_name`."""
    decl_vals: list[str] = []
    after_dd = False
    allow_plus = exe in ("declare", "local", "typeset")
    for tok in seg.arg_tokens:
        if token_is_dynamic(tok) or has_unquoted_brace_expansion(tok):
            return True
        lit = (tok.unquoted_literal_value or "").replace("\\\n", "")
        if not after_dd and lit == "--":
            after_dd = True
            continue
        if not after_dd and len(lit) > 1 and lit[0] == "-":
            if not lit.startswith("--") and (
                    (exe in DECL_BUILTINS and "n" in lit[1:]) or
                    (allow_plus and "i" in lit[1:])):
                return True
            continue
        if not after_dd and allow_plus and len(lit) > 1 and lit[0] == "+":
            continue
        decl_vals.append(lit)
        lhs = split_decl_lhs(lit)
        if base_var_name(lhs) == var_name or subscripts_mutate(lhs, var_name):
            return True
    return len(decl_vals) > 1 and subscripts_mutate(
        " ".join(decl_vals), var_name, require_assign=(exe != "unset"))


def _header_mutates_var(seg: ScannedShellSegment, var_name: str) -> bool:
    """Checks compound headers (`for`/`select`/`((...))`/`[[...]]`)."""
    hk = seg.header_kind
    if hk in (CommandHeaderKind.FOR, CommandHeaderKind.SELECT):
        if not seg.tokens:
            return False
        first = seg.tokens[0]
        head_val = (first.unquoted_literal_value if first.unquoted_literal_value
                    is not None else first.raw_text.replace("\\\n", ""))
        return base_var_name(head_val) == var_name
    if hk in (CommandHeaderKind.ARITH_CMD, CommandHeaderKind.FOR_ARITH):
        return arith_mutates_var(seg.raw_text, var_name)
    if hk == CommandHeaderKind.COND:
        toks = seg.tokens
        for idx, tok in enumerate(toks[:-1]):
            if (tok.unquoted_literal_value or "") == "-v" and token_is_dynamic(
                    toks[idx + 1]):
                return True
        if not any((t.unquoted_literal_value or "") in _COND_ARITH_OPS
                   for t in toks):
            return False
        joined = " ".join(_tok_text(t) for t in toks)
        return (arith_mutates_var(seg.raw_text, var_name) or
                arith_mutates_var(joined, var_name) or any(
                    arith_mutates_var(_tok_text(t), var_name) for t in toks))
    return False


def segment_subscript_mutates_var(seg: ScannedShellSegment,
                                  var_name: str | None = None) -> bool:
    """True when bracketed array-subscript arithmetic in `seg` mutates a var."""
    span = seg.source_span
    if span is not None:
        if any(subscripts_mutate((a.assignment_name or "").replace("\\\n", ""),
                                 var_name) for a in span.assignments):
            return True
        arr_buf: list[str] = []
        in_array = False
        for tok in span.tokens:
            if tok.paren_role == ParenRole.ARRAY_OPEN:
                in_array, arr_buf = True, []
            elif tok.paren_role == ParenRole.ARRAY_CLOSE:
                if subscripts_mutate(" ".join(arr_buf), var_name,
                                     require_assign=True):
                    return True
                in_array, arr_buf = False, []
            elif in_array:
                arr_buf.append(_tok_text(tok))
        if in_array and subscripts_mutate(" ".join(arr_buf), var_name):
            return True
    if subscripts_mutate(seg.raw_text.replace("\\\n", ""), var_name,
                         require_assign=True):
        return True
    return bool(seg.tokens and subscripts_mutate(
        " ".join(_tok_text(t) for t in seg.tokens), var_name,
        require_assign=True))


def _sub_expands_multi_word(sub: SubstitutionSpan) -> bool:
    """True when `sub` can expand into multiple argv words."""
    if not sub.in_double_quotes:
        if sub.kind == SubstitutionKind.LOCALE_QUOTE:
            return any(_sub_expands_multi_word(c) for c in sub.children)
        return True
    inner = sub.inner_text.replace("\\\n", "")
    if sub.kind == SubstitutionKind.VARIABLE:
        return inner == "@"
    if sub.kind != SubstitutionKind.PARAMETER or inner.startswith("#"):
        return False
    if (inner == "@" or (inner.startswith("@") and not inner[1].isalnum()) or
            "[@]" in inner or (inner.startswith("!") and inner.endswith("@"))):
        return True
    return any(_sub_expands_multi_word(c) for c in sub.children)


def _has_unquoted_wildcard(tok: ShellToken) -> bool:
    """True when an unquoted fragment contains `*` or `?` pathname globs."""
    if not tok.has_unquoted_glob:
        return False
    return any(p.kind == QuoteKind.UNQUOTED and
               ("*" in (p.literal_value or "") or "?" in
                (p.literal_value or "")) for p in tok.parts)


def test_v_mutates_var(seg: ScannedShellSegment,
                       var_name: str | None = None) -> bool:
    """True when `test`/`[` `-v` evaluates a bracketed subscript mutating var."""
    if normalize_exe_base(seg.executable) not in ("test", "["):
        return False
    args = seg.arg_tokens
    for tok in args:
        if (tok.unterminated or tok.has_nul_byte or
                has_unquoted_brace_expansion(tok) or
                _has_unquoted_wildcard(tok) or
                any(_sub_expands_multi_word(s) for s in tok.substitutions)):
            return True
    for idx, tok in enumerate(args[:-1]):
        lit = (tok.unquoted_literal_value or "").replace("\\\n", "")
        may_be_v = (lit == "-v" or token_is_dynamic(tok) or
                    (tok.has_unquoted_glob and lit.startswith(("-", "["))))
        if not may_be_v:
            continue
        nxt = args[idx + 1]
        if (token_is_dynamic(nxt) or has_unquoted_brace_expansion(nxt) or
                subscripts_mutate(_tok_text(nxt), var_name)):
            return True
    return False


def _coproc_targets_var(seg: ScannedShellSegment, var_name: str) -> bool:
    """Returns True when `coproc` assigns its FD array to `var_name`."""
    pk = seg.prefix_keywords
    return any(
        (pk[i + 1].replace("\\\n", "") if i + 1 < len(pk) else "COPROC") ==
        var_name for i, kw in enumerate(pk) if kw == "coproc")


def _has_var_mutation(
    var_name: str, segments: Sequence[ScannedShellSegment],
    lex_result: ShellLexResult,
    nested_compound_redirects: Sequence[ShellRedirect] = ()
) -> bool:
    """Returns True when `var_name` may be assigned, appended, or unset."""
    if any(
            base_var_name(fv) == var_name for fv in iter_command_fd_vars(
                segments, lex_result, nested_compound_redirects)):
        return True
    if any(
            sub_mutates_var(sub, var_name)
            for sub in iter_command_substitutions(segments, lex_result,
                                                  nested_compound_redirects)):
        return True
    prefixes = (f"{var_name}=", f"{var_name}+=", f"{var_name}[")
    for seg in segments:
        exe = normalize_exe_base(seg.executable)
        if clears_env(seg) or _coproc_targets_var(seg, var_name):
            return True
        if exe in DECL_BUILTINS or exe == "unset":
            if _decl_or_unset_targets_var(seg, exe, var_name):
                return True
        elif exe in MUTATING_BUILTINS or (
                exe == "printf" and not is_safe_printf_builtin(seg)[0]):
            return True
        if (seg.is_compound_header and
                seg.header_kind in MUTATING_HEADER_KINDS and
                _header_mutates_var(seg, var_name)):
            return True
        span = seg.source_span
        if (span is not None and any(
                base_var_name((a.assignment_name or "").replace("\\\n", "")) ==
                var_name for a in span.assignments)):
            return True
        if (segment_subscript_mutates_var(seg, var_name) or
                test_v_mutates_var(seg, var_name) or any(
                    w.replace("\\\n", "").startswith(prefixes)
                    for w in seg.raw_words)):
            return True
        for tok in seg.tokens:
            if (tok.unquoted_literal_value or "").replace(
                    "\\\n", "").startswith(prefixes):
                return True
            op = extract_token_assignment(tok, allow_quoted_name=True)
            if op is not None and base_var_name(op.name) == var_name:
                return True
    return False


def has_ifs_mutation(
    segments: Sequence[ScannedShellSegment], lex_result: ShellLexResult, *,
    nested_compound_redirects: Sequence[ShellRedirect] = ()
) -> bool:
    """Returns True if the command may modify `IFS` before expansion."""
    return _has_var_mutation("IFS", segments, lex_result,
                             nested_compound_redirects)


def has_home_mutation(
    segments: Sequence[ScannedShellSegment], lex_result: ShellLexResult, *,
    nested_compound_redirects: Sequence[ShellRedirect] = ()
) -> bool:
    """Returns True when the command may modify `HOME` before tilde lookup."""
    return _has_var_mutation("HOME", segments, lex_result,
                             nested_compound_redirects)


__all__: Final[tuple[str, ...]] = (
    "ARITH_ANY_ASSIGN_RE", "DECL_BUILTINS", "MUTATING_BUILTINS",
    "MUTATING_HEADER_KINDS", "arith_mutates_var", "base_var_name", "clears_env",
    "extract_bracket_subscript", "has_home_mutation", "has_ifs_mutation",
    "is_indirect_param_expansion", "iter_bracket_subscripts",
    "iter_command_fd_vars", "iter_command_substitutions",
    "segment_subscript_mutates_var", "sub_mutates_any_var",
    "test_v_mutates_var", "wrapper_prefix_tokens")
