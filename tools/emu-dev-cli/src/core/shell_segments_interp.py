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
"""Pure zero-I/O non-POSIX interpreter inline-code and stdin classifiers.

Internal helper module; downstream callers should import via
`core.shell_segments`. Uses a single declarative option-aware table scanner
so 2-argument flags (`perl -I /tmp -e`, `node -r fs -e`, `ruby -r json -e`,
`php -d x=1 -r`, `lua -l mod -e`, `osascript -l JavaScript -e`,
`pwsh -ExecutionPolicy Bypass -Command`) are consumed accurately and attached
include paths like `perl -I/home/dev script.pl` never false-positive.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from core.shell_lexer import ShellCommandSpan, ShellRedirect, ShellToken
from core.shell_wrappers import PYTHON_BIN_RE

__PURE_ZERO_IO__: Final[bool] = True

# File-input redirection operators targeting stdin (`fd in (None, "0")`).
FILE_STDIN_OPS: Final[frozenset[str]] = frozenset({"<", "<>", "<&"})

# Interpreters flagged when reading code from stdin with no script file arg.
_NON_POSIX_STDIN_INTERPRETERS: Final[frozenset[str]] = frozenset({
    "expect",
    "lua",
    "node",
    "nodejs",
    "osascript",
    "perl",
    "php",
    "powershell",
    "pwsh",
    "ruby",
    "tclsh",
})

# Stdin path aliases accepted as non-file positional operands.
STDIN_PATH_ALIASES: Final[frozenset[str]] = frozenset({
    "-",
    "/dev/fd/0",
    "/dev/stdin",
    "/proc/self/fd/0",
})


@dataclass(frozen=True, slots=True)
class _InterpOptionRule:
    """Declarative inline-code and 2-arg option schema for one interpreter."""

    label: str
    short_inline_chars: frozenset[str] = frozenset()
    short_value_chars: frozenset[str] = frozenset()
    short_attached_only_chars: frozenset[str] = frozenset()
    long_inline_flags: frozenset[str] = frozenset()
    long_value_flags: frozenset[str] = frozenset()
    case_insensitive_flags: bool = False
    inline_flags_ci: frozenset[str] = frozenset()
    value_flags_ci: frozenset[str] = frozenset()


_NODE_RULE = _InterpOptionRule(
    label="Node.js",
    short_inline_chars=frozenset({"e", "p"}),
    short_value_chars=frozenset({"C", "r"}),
    long_inline_flags=frozenset({"--eval", "--print"}),
    long_value_flags=frozenset({
        "--conditions",
        "--env-file",
        "--env-file-if-exists",
        "--import",
        "--input-type",
        "--loader",
        "--require",
        "--title",
    }),
)
_PWSH_RULE = _InterpOptionRule(
    label="PowerShell",
    case_insensitive_flags=True,
    inline_flags_ci=frozenset({
        "-c",
        "-command",
        "-e",
        "-enc",
        "-encodedcommand",
    }),
    value_flags_ci=frozenset({
        "-configurationfile",
        "-configurationname",
        "-custompipename",
        "-ep",
        "-executionpolicy",
        "-inputformat",
        "-outputformat",
        "-settingsfile",
        "-wd",
        "-workingdirectory",
    }),
)
_PYTHON_VAL_FLAGS: Final[frozenset[str]] = frozenset({
    "-W",
    "-X",
    "--check-hash-based-pycs",
})
_INTERP_RULES: Final[Mapping[str, _InterpOptionRule]] = MappingProxyType({
    "lua":
        _InterpOptionRule(
            label="lua",
            short_inline_chars=frozenset({"e"}),
            short_value_chars=frozenset({"l"}),
        ),
    "node":
        _NODE_RULE,
    "nodejs":
        _NODE_RULE,
    "osascript":
        _InterpOptionRule(
            label="osascript",
            short_inline_chars=frozenset({"e"}),
            short_value_chars=frozenset({"l", "s"}),
        ),
    "perl":
        _InterpOptionRule(
            label="Perl",
            short_inline_chars=frozenset({"e", "E"}),
            short_value_chars=frozenset({"I", "m", "M", "x"}),
            short_attached_only_chars=frozenset({"C", "d", "F", "i", "l", "0"}),
        ),
    "php":
        _InterpOptionRule(
            label="php",
            short_inline_chars=frozenset({"r", "B", "E", "R"}),
            short_value_chars=frozenset({"c", "d", "F", "z"}),
            long_inline_flags=frozenset({"--run"}),
            long_value_flags=frozenset({"--define", "--php-ini"}),
        ),
    "powershell":
        _PWSH_RULE,
    "pwsh":
        _PWSH_RULE,
    "ruby":
        _InterpOptionRule(
            label="Ruby",
            short_inline_chars=frozenset({"e"}),
            short_value_chars=frozenset({"C", "E", "F", "I", "K", "r", "x"}),
            long_value_flags=frozenset({"--encoding", "--external-encoding"}),
        ),
})


def is_stdin_fd(fd: str | None, fd_is_var: bool) -> bool:
    """Returns True when a redirection targets fd 0 (default stdin)."""
    # Avoid `int(fd)` so unbounded zero strings cannot trigger CPython's
    # `int_max_str_digits` (4300-digit) ValueError conversion limit.
    return (not fd_is_var) and (fd is None or (bool(fd) and fd.isascii() and
                                               set(fd) <= {"0"}))


def select_last_stdin_redirect(
    redirects: Sequence[ShellRedirect],) -> tuple[str, ShellRedirect | None]:
    """Identifies the winning stdin redirection attached to a command span."""
    last_kind = ""
    last_redir: ShellRedirect | None = None
    for redir in redirects:
        if not is_stdin_fd(redir.fd, redir.fd_is_var):
            continue
        if redir.operator in ("<<", "<<-"):
            last_kind = "heredoc"
            last_redir = redir
        elif redir.operator == "<<<":
            last_kind = "herestring"
            last_redir = redir
        elif redir.operator in FILE_STDIN_OPS:
            last_kind = "file"
            last_redir = redir
    return (last_kind, last_redir)


def has_any_stdin_feed(
        span: ShellCommandSpan,
        extra_stdin_redirects: Sequence[ShellRedirect] = (),
) -> bool:
    """Returns True if `span` receives pipe/heredoc/herestring/file stdin."""
    if span.piped_from_previous:
        return True
    kind, _ = select_last_stdin_redirect(span.redirects)
    if kind:
        return True
    ext_kind, _ = select_last_stdin_redirect(extra_stdin_redirects)
    return bool(ext_kind)


def _scan_interp_options(
    exe: str,
    rule: _InterpOptionRule,
    arg_tokens: Sequence[ShellToken],
) -> tuple[str | None, int, bool]:
    """Scans leading interpreter options returning `(reason, pos, has_file)`."""
    idx = 0
    n = len(arg_tokens)
    saw_file_flag = False
    while idx < n:
        tok = arg_tokens[idx]
        lit = tok.unquoted_literal_value
        if tok.has_dynamic_expansion or lit is None:
            return (
                f"Dynamic option or operand {tok.raw_text!r} on {exe!r}.",
                idx,
                False,
            )
        if lit == "--":
            idx += 1
            break
        if lit == "-" or not lit.startswith("-"):
            break

        if rule.case_insensitive_flags:
            low = lit.lower()
            base = low.split("=", 1)[0]
            if base in rule.inline_flags_ci:
                return (f"Inline {rule.label} code flag {lit!r}.", idx, False)
            if base in rule.value_flags_ci:
                idx += 1 if "=" in low else 2
                continue
            if base in ("-f", "-file"):
                if "=" in low:
                    saw_file_flag = (low.split("=", 1)[1]
                                     not in STDIN_PATH_ALIASES)
                    idx = idx + 1 if saw_file_flag else n
                    break
                idx += 1
                break
            idx += 1
            continue

        if lit.startswith("--"):
            base = lit.split("=", 1)[0]
            if base in rule.long_inline_flags:
                return (f"Inline {rule.label} code option {lit!r}.", idx, False)
            if exe == "php" and base == "--file":
                if "=" in lit:
                    saw_file_flag = lit.split("=",
                                              1)[1] not in STDIN_PATH_ALIASES
                    idx += 1
                else:
                    saw_file_flag = idx + 1 < n and (
                        arg_tokens[idx + 1].unquoted_literal_value
                        not in STDIN_PATH_ALIASES)
                    idx += 2
                continue
            if base in rule.long_value_flags:
                idx += 1 if "=" in lit else 2
                continue
            idx += 1
            continue

        # Short option / cluster (`-nr`, `-I/home/dev`, `-I /tmp`, `-d x=1`).
        chars = lit[1:]
        step = 1
        for c_idx, ch in enumerate(chars):
            if ch in rule.short_inline_chars:
                return (f"Inline {rule.label} code flag in {lit!r}.", idx,
                        False)
            if exe == "php" and ch == "f":
                if c_idx + 1 < len(chars):
                    saw_file_flag = chars[c_idx + 1:] not in STDIN_PATH_ALIASES
                else:
                    saw_file_flag = idx + 1 < n and (
                        arg_tokens[idx + 1].unquoted_literal_value
                        not in STDIN_PATH_ALIASES)
                    step = 2
                break
            if ch in rule.short_value_chars:
                if c_idx + 1 >= len(chars):
                    step = 2
                break
            if ch in rule.short_attached_only_chars:
                break
        idx += step
    return (None, idx, saw_file_flag)


def has_positional_script_operand(
    arg_tokens: Sequence[ShellToken],
    *,
    exe: str = "",
) -> bool:
    """Returns True if `arg_tokens` has a non-option script filename."""
    idx = 0
    n = len(arg_tokens)
    is_py = bool(PYTHON_BIN_RE.match(exe))
    while idx < n:
        tok = arg_tokens[idx]
        lit = tok.unquoted_literal_value
        if lit is None:
            return False
        if lit == "--":
            idx += 1
            break
        if lit in STDIN_PATH_ALIASES:
            return False
        if not lit.startswith("-"):
            return True
        if is_py and lit in _PYTHON_VAL_FLAGS:
            idx += 2
            continue
        idx += 1
    return (idx < n and
            arg_tokens[idx].unquoted_literal_value not in STDIN_PATH_ALIASES)


def check_non_posix_interpreter_reason(
        exe: str,
        arg_tokens: Sequence[ShellToken],
        span: ShellCommandSpan,
        extra_stdin_redirects: Sequence[ShellRedirect] = (),
) -> str | None:
    """Returns an indirect-exec reason for non-POSIX inline/stdin execution."""
    is_python = bool(PYTHON_BIN_RE.match(exe))
    rule = _INTERP_RULES.get(exe)
    if rule is not None:
        reason, first_pos, saw_file = _scan_interp_options(
            exe, rule, arg_tokens)
        if reason is not None:
            return reason
        has_script = saw_file or (first_pos < len(arg_tokens) and
                                  arg_tokens[first_pos].unquoted_literal_value
                                  not in STDIN_PATH_ALIASES)
        if not has_script and has_any_stdin_feed(span, extra_stdin_redirects):
            return f"Stdin-fed non-POSIX interpreter invocation {exe!r}."
        return None

    if ((is_python or exe in _NON_POSIX_STDIN_INTERPRETERS) and
            has_any_stdin_feed(span, extra_stdin_redirects) and
            not has_positional_script_operand(arg_tokens, exe=exe)):
        return f"Stdin-fed non-POSIX interpreter invocation {exe!r}."
    return None
