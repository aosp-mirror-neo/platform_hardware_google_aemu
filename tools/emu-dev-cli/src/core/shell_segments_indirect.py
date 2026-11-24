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
"""Pure zero-I/O shell `-c`/stdin extraction and indirect-exec classifiers.

Internal helper module; downstream callers should import via
`core.shell_segments`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from core.shell_lexer import (
    HeredocRedirect,
    HerestringRedirect,
    ShellCommandSpan,
    ShellRedirect,
    ShellToken,
    SubstitutionKind,
)
from core.shell_segments_interp import (
    STDIN_PATH_ALIASES,
    check_non_posix_interpreter_reason,
    select_last_stdin_redirect,
)
from core.shell_segments_types import (
    POSIX_SHELL_NAMES,
    STRICT_POSIX_SHELL_NAMES,
    SegmentOrigin,
)

__PURE_ZERO_IO__: Final[bool] = True

# Always indirect-exec shell builtins / launch utilities.
_ALWAYS_INDIRECT_COMMANDS: Final[frozenset[str]] = frozenset({
    ".",
    "eval",
    "source",
    "xargs",
})

# `find(1)` actions that spawn external commands per match.
_FIND_EXEC_FLAGS: Final[frozenset[str]] = frozenset({
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
})

# Short/long flags for POSIX/Bash/Zsh/Ksh/Dash shell option scanning.
_SHELL_SHORT_BOOL_CHARS: Final[frozenset[str]] = frozenset(
    "abefhiklmnprstuvxBCEHPT")
_SHELL_SHORT_VAL_CHARS: Final[frozenset[str]] = frozenset("oO")
_SHELL_LONG_BOOL_FLAGS: Final[frozenset[str]] = frozenset({
    "--debugger",
    "--login",
    "--noediting",
    "--noprofile",
    "--norc",
    "--posix",
    "--restricted",
    "--verbose",
})
_SHELL_LONG_QUERY_FLAGS: Final[frozenset[str]] = frozenset({
    "--help",
    "--version",
})
_SHELL_LONG_VALUE_FLAGS: Final[frozenset[str]] = frozenset({
    "--init-file",
    "--rcfile",
})
_HEREDOC_UNESCAPE_SEQUENCES: Final[tuple[str, ...]] = (
    "\\$",
    "\\`",
    "\\\\",
    "\\\n",
    "\\\r\n",
)
_PROC_SUB_KINDS: Final[frozenset[SubstitutionKind]] = frozenset({
    SubstitutionKind.PROCESS_IN,
    SubstitutionKind.PROCESS_OUT,
})


@dataclass(frozen=True, slots=True)
class NestedScriptBody:
    """One literal child script to parse recursively in POSIX post-order."""

    text: str
    origin: SegmentOrigin
    strict_posix: bool = False
    is_heredoc_unquoted: bool = False


@dataclass(frozen=True, slots=True)
class IndirectExecAssessment:
    """Classification of nested shell scripts and indirect execution risks."""

    nested_scripts: tuple[NestedScriptBody, ...] = ()
    is_indirect_exec: bool = False
    reasons: tuple[str, ...] = ()


def _indirect(reason: str) -> IndirectExecAssessment:
    return IndirectExecAssessment(is_indirect_exec=True, reasons=(reason,))


def _has_process_sub(tok: ShellToken) -> bool:
    return any(s.kind in _PROC_SUB_KINDS for s in tok.substitutions)


def _merge_rcfile_reason(
    assessment: IndirectExecAssessment,
    exe: str,
    saw_rcfile: bool,
) -> IndirectExecAssessment:
    if not saw_rcfile:
        return assessment
    reason = (
        f"Shell {exe!r} specifies '--rcfile'/'--init-file' startup script; "
        "failing closed.")
    return IndirectExecAssessment(
        nested_scripts=assessment.nested_scripts,
        is_indirect_exec=True,
        reasons=(*assessment.reasons, reason),
    )


def _assess_heredoc_stdin(
    exe: str,
    hd: HeredocRedirect,
    strict: bool,
) -> IndirectExecAssessment:
    """Lowers a shell stdin heredoc; fails closed on expansions or escapes."""
    unquoted = not hd.delimiter_quoted
    body = (NestedScriptBody(
        text=hd.body_text,
        origin=SegmentOrigin.SHELL_STDIN_HEREDOC,
        strict_posix=strict,
        is_heredoc_unquoted=unquoted,
    ),)
    if hd.unterminated:
        return IndirectExecAssessment(
            nested_scripts=body,
            is_indirect_exec=True,
            reasons=(
                f"Unterminated heredoc fed to shell interpreter {exe!r}.",),
        )
    if unquoted and (hd.has_dynamic_expansion or bool(hd.substitutions) or any(
            seq in hd.raw_body_text for seq in _HEREDOC_UNESCAPE_SEQUENCES)):
        return IndirectExecAssessment(
            nested_scripts=body,
            is_indirect_exec=True,
            reasons=(
                "Unquoted heredoc with outer expansions/escapes fed to shell "
                f"{exe!r}.",),
        )
    return IndirectExecAssessment(nested_scripts=body)


@dataclass(frozen=True, slots=True)
class _PosixShellOptions:
    """Parsed leading POSIX shell flags and positional index."""

    idx: int
    dash_c: bool
    dash_s: bool
    saw_rcfile: bool


def _scan_short_posix_cluster(
    exe: str,
    lit: str,
    idx: int,
    n: int,
) -> tuple[int, bool, bool, IndirectExecAssessment | None]:
    """Scans one short option cluster (`-euo`, `-ce`, `+e`) for POSIX shells."""
    prefix, chars = lit[0], lit[1:]
    dash_c = False
    dash_s = False
    step = 1
    for c_idx, ch in enumerate(chars):
        if ch == "c" and prefix == "-":
            dash_c = True
        elif ch == "s" and prefix == "-":
            dash_s = True
        elif ch in _SHELL_SHORT_VAL_CHARS:
            if c_idx + 1 >= len(chars):
                if idx + 1 >= n:
                    err = _indirect(
                        f"Missing arg for {exe!r} option '{prefix}{ch}'.")
                    return (step, dash_c, dash_s, err)
                step = 2
            break
        elif ch not in _SHELL_SHORT_BOOL_CHARS:
            err = _indirect(
                f"Unknown option '{prefix}{ch}' in {lit!r} on {exe!r}.")
            return (step, dash_c, dash_s, err)
    return (step, dash_c, dash_s, None)


def _parse_long_posix_option(
    exe: str,
    lit: str,
    idx: int,
    n: int,
) -> tuple[int, bool, IndirectExecAssessment | None]:
    """Parses one `--...` option returning `(step, saw_rcfile, early_err)`."""
    if "=" in lit:
        fname = lit.split("=", 1)[0]
        if fname in _SHELL_LONG_VALUE_FLAGS:
            return (1, True, None)
        return (1, False,
                _indirect(f"Unrecognized shell option {lit!r} on {exe!r}."))
    if lit in _SHELL_LONG_BOOL_FLAGS:
        return (1, False, None)
    if lit in _SHELL_LONG_VALUE_FLAGS:
        if idx + 1 >= n:
            return (1, False,
                    _indirect(f"Missing operand for {exe!r} option {lit!r}."))
        return (2, True, None)
    return (1, False,
            _indirect(f"Unrecognized shell option {lit!r} on {exe!r}."))


def _parse_posix_shell_options(
    exe: str,
    arg_tokens: Sequence[ShellToken],
) -> tuple[_PosixShellOptions | None, IndirectExecAssessment | None]:
    """Scans leading options on `sh`/`bash`/`zsh`/`dash`/`ksh`."""
    dash_c = False
    dash_s = False
    saw_rcfile = False
    idx = 0
    n = len(arg_tokens)

    while idx < n:
        tok = arg_tokens[idx]
        lit = tok.unquoted_literal_value
        if tok.has_dynamic_expansion or lit is None:
            if _has_process_sub(tok):
                return (None,
                        _indirect(f"Shell {exe!r} executes process sub "
                                  f"{tok.raw_text!r}."))
            return (None,
                    _indirect(f"Dynamic token {tok.raw_text!r} passed to "
                              f"shell {exe!r}."))
        if lit in _SHELL_LONG_QUERY_FLAGS:
            return (None, IndirectExecAssessment())
        if lit in ("--", "-"):
            idx += 1
            break
        if lit.startswith("--"):
            step, is_rc, err = _parse_long_posix_option(exe, lit, idx, n)
            if err is not None:
                return (None, err)
            saw_rcfile = saw_rcfile or is_rc
            idx += step
            continue
        if not lit.startswith(("-", "+")) or len(lit) == 1:
            break
        step, hit_c, hit_s, err = _scan_short_posix_cluster(exe, lit, idx, n)
        if err is not None:
            return (None, err)
        dash_c = dash_c or hit_c
        dash_s = dash_s or hit_s
        idx += step

    return (_PosixShellOptions(idx, dash_c, dash_s, saw_rcfile), None)


def _assess_posix_shell_stdin(
    exe: str,
    arg_tokens: Sequence[ShellToken],
    opts: _PosixShellOptions,
    span: ShellCommandSpan,
    strict: bool,
    extra_stdin_redirects: Sequence[ShellRedirect],
) -> IndirectExecAssessment:
    """Resolves stdin execution (`bash`, `bash -s`, `bash -`, redirects)."""
    reads_stdin = opts.dash_s or opts.idx >= len(arg_tokens)
    if not reads_stdin:
        first_op = arg_tokens[opts.idx]
        if _has_process_sub(first_op):
            return _indirect(f"Shell {exe!r} executes process sub "
                             f"{first_op.raw_text!r}.")
        if first_op.unquoted_literal_value not in STDIN_PATH_ALIASES:
            return IndirectExecAssessment()

    # Stdin precedence: explicit redirect on span > pipeline > enclosing
    # compound-block stdin redirect (`{ sh; } <<'EOF'`, `(bash) <<< '...'`).
    stdin_kind, stdin_redir = select_last_stdin_redirect(span.redirects)
    if not stdin_kind and span.piped_from_previous:
        return _indirect(f"Piped stdin fed to shell interpreter {exe!r}.")
    if not stdin_kind and extra_stdin_redirects:
        stdin_kind, stdin_redir = select_last_stdin_redirect(
            extra_stdin_redirects)

    if stdin_kind == "heredoc" and stdin_redir is not None:
        hd = stdin_redir.heredoc
        if hd is not None:
            return _assess_heredoc_stdin(exe, hd, strict)
    if stdin_kind == "herestring" and stdin_redir is not None:
        hs: HerestringRedirect | None = stdin_redir.herestring
        if hs is not None:
            if hs.has_dynamic_expansion or hs.unquoted_literal_value is None:
                return _indirect(
                    f"Dynamic herestring piped into shell {exe!r}.")
            return IndirectExecAssessment(nested_scripts=(NestedScriptBody(
                text=hs.unquoted_literal_value,
                origin=SegmentOrigin.SHELL_STDIN_HERESTRING,
                strict_posix=strict,
            ),))
    if stdin_kind == "file":
        return _indirect(
            f"File-redirected stdin fed to shell interpreter {exe!r}.")
    return IndirectExecAssessment()


def _assess_posix_shell(
    exe: str,
    arg_tokens: Sequence[ShellToken],
    span: ShellCommandSpan,
    extra_stdin_redirects: Sequence[ShellRedirect] = (),
) -> IndirectExecAssessment:
    """Analyzes `sh`/`bash`/`zsh`/`dash`/`ksh` options for `-c` or stdin."""
    opts, early = _parse_posix_shell_options(exe, arg_tokens)
    if early is not None or opts is None:
        return early if early is not None else IndirectExecAssessment()
    strict = exe in STRICT_POSIX_SHELL_NAMES
    if opts.dash_c:
        if opts.idx >= len(arg_tokens):
            return _indirect(f"Missing command string after '{exe} -c'.")
        cmd_tok = arg_tokens[opts.idx]
        if (cmd_tok.has_dynamic_expansion or
                cmd_tok.unquoted_literal_value is None):
            return _indirect(f"Dynamic command string passed to '{exe} -c'.")
        res = IndirectExecAssessment(nested_scripts=(NestedScriptBody(
            text=cmd_tok.unquoted_literal_value,
            origin=SegmentOrigin.SHELL_DASH_C,
            strict_posix=strict,
        ),))
        return _merge_rcfile_reason(res, exe, opts.saw_rcfile)
    res = _assess_posix_shell_stdin(
        exe,
        arg_tokens,
        opts,
        span,
        strict,
        extra_stdin_redirects,
    )
    return _merge_rcfile_reason(res, exe, opts.saw_rcfile)


def assess_command_indirection(
    executable: str | None,
    arg_tokens: Sequence[ShellToken],
    span: ShellCommandSpan,
    *,
    is_lookup_query: bool,
    extra_stdin_redirects: Sequence[ShellRedirect] = (),
) -> IndirectExecAssessment:
    """Evaluates nested POSIX shell scripts and `is_indirect_exec` flags."""
    if executable is None or is_lookup_query:
        return IndirectExecAssessment()
    exe = executable.lower()
    if exe in _ALWAYS_INDIRECT_COMMANDS:
        return _indirect(f"Indirect execution command {exe!r}.")
    if exe == "find":
        for tok in arg_tokens:
            if tok.unquoted_literal_value in _FIND_EXEC_FLAGS:
                return _indirect("Command-executing 'find' action "
                                 f"{tok.unquoted_literal_value!r}.")
        return IndirectExecAssessment()
    if exe in POSIX_SHELL_NAMES:
        return _assess_posix_shell(
            exe,
            arg_tokens,
            span,
            extra_stdin_redirects=extra_stdin_redirects,
        )
    reason = check_non_posix_interpreter_reason(
        exe,
        arg_tokens,
        span,
        extra_stdin_redirects=extra_stdin_redirects,
    )
    return _indirect(reason) if reason is not None else IndirectExecAssessment()
