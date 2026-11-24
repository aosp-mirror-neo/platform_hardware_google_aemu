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
"""Pure zero-I/O Layer-4 `git commit` token parser and trailer helpers.

Consumes Layer-1 option tables exclusively through the public `core.git_argv`
facade, pure dialect specs from `lib.commit_dialect_specs`, and pure token
predicates from `upload_sibling_policy`, keeping zero filesystem, env, or
transitive I/O module imports.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import re
from typing import Final, TYPE_CHECKING

from commands.harness.git_global_scan import GitGlobalTokenScan
from commands.harness.upload_sibling_policy import (
    has_unquoted_brace_expansion,
    token_is_dynamic,
)
from core.git_argv import (
    COMMIT_ALL_LONG_FLAGS,
    COMMIT_HELP_LONG_FLAGS,
    COMMIT_OPTIONAL_VALUE_LONG_FLAGS,
    COMMIT_SHORT_BOOL_CHARS,
    COMMIT_SHORT_OPTIONAL_CHARS,
    COMMIT_SHORT_VALUE_CHARS,
    COMMIT_VALUE_LONG_FLAGS,
    resolve_long_flag_prefix,
)
from lib.commit_dialect_specs import contains_banned_codename

if TYPE_CHECKING:
    from core.shell_lexer import ShellToken
    from lib.commit_dialect_specs import DialectSpec

__PURE_ZERO_IO__: Final[bool] = True

# Matches `--trailer` key/value input (`Key: val` or `Key=val`).
_TRAILER_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*([A-Za-z0-9_-]+)[ \t]*[:=][ \t]*(.*)$")

# Matches existing RFC 822-style colon trailer lines recognized by live
# `git 2.56.1 interpret-trailers` (`trailer.c`: `[A-Za-z0-9-]+`, optional
# horizontal whitespace before `:`, no `_` or `=`).
_INTERPRET_TRAILER_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9-]+[ \t]*:")

_SIMPLE_VAR_RE: Final[re.Pattern[str]] = re.compile(
    r'\A"?\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))"?\Z')

_DOUBLE_QUOTED_SIMPLE_VAR_RE: Final[re.Pattern[str]] = re.compile(
    r'\A"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))"\Z')

# Git-generated trailer prefixes recognized inside mixed trailing paragraphs
# (`git 2.56.1` `trailer.c`).
_GIT_GENERATED_TRAILER_PREFIXES: Final[tuple[str, ...]] = (
    "Signed-off-by: ",
    "(cherry picked from commit ",
)


@dataclass(frozen=True, slots=True)
class CommitFileArg:
    """Recorded `-F` / `--file` argument token and optional static literal."""

    token: ShellToken
    literal_path: str | None
    has_trailing_tokens: bool = False


@dataclass(frozen=True, slots=True)
class ParsedCommitFlags:
    """Immutable, fail-closed `git commit` option parse outcome."""

    amend: bool = False
    no_edit: bool = False
    messages: tuple[str, ...] = ()
    file_args: tuple[CommitFileArg, ...] = ()
    trailers: tuple[str, ...] = ()
    error: str | None = None


def _fail_flags(message: str) -> ParsedCommitFlags:
    return ParsedCommitFlags(error=message)


def is_double_quoted_simple_var(tok: ShellToken) -> bool:
    """Returns True when `tok` is strictly a double-quoted scalar `\"$VAR\"`."""
    if (tok.unterminated or tok.has_nul_byte or tok.has_unquoted_glob or
            len(tok.substitutions) != 1):
        return False
    sub = tok.substitutions[0]
    if not sub.in_double_quotes or sub.unterminated:
        return False
    return bool(_DOUBLE_QUOTED_SIMPLE_VAR_RE.match(tok.raw_text))


def extract_simple_var_name(tok: ShellToken) -> str | None:
    """Returns `NAME` strictly for `$NAME`/`${NAME}`/`\"$NAME\"`/`\"${NAME}\"`."""
    if (tok.unterminated or tok.has_nul_byte or tok.has_unquoted_glob or
            len(tok.substitutions) != 1):
        return None
    raw = tok.raw_text
    if raw.startswith('"') != raw.endswith('"'):
        return None
    if raw.startswith('"') and not is_double_quoted_simple_var(tok):
        return None
    match = _SIMPLE_VAR_RE.match(raw)
    return (match.group(1) or match.group(2)) if match else None


@dataclass(slots=True)
class _CommitParseState:
    amend: bool = False
    no_edit: bool = False
    messages: list[str] = field(default_factory=list)
    file_args: list[CommitFileArg] = field(default_factory=list)
    trailers: list[str] = field(default_factory=list)


def extract_commit_sub_tokens(
    scan: GitGlobalTokenScan,
    *,
    is_dashed_commit: bool,
    has_env_dir_override: bool,
) -> tuple[tuple[ShellToken, ...], bool] | None:
    """Slices post-`commit` `ShellToken`s plus dir-flag bit from a global scan."""
    if scan.dynamic_error is not None or scan.missing_operand_flag is not None:
        return None
    if is_dashed_commit:
        return (scan.subcommand_tokens, has_env_dir_override)
    if scan.subcommand is None or scan.subcommand.lower() != "commit":
        return None
    return (scan.subcommand_tokens, has_env_dir_override or scan.has_dir_flag)


def _record_value_operand(
    canonical: str,
    opt_label: str,
    val_tok: ShellToken,
    has_trailing: bool,
    state: _CommitParseState,
) -> str | None:
    """Validates and records a separate value operand for `-x`/`--flag`."""
    is_dyn = token_is_dynamic(val_tok)
    if not is_dyn and (val_tok.has_unquoted_glob or
                       has_unquoted_brace_expansion(val_tok)):
        return (f"cannot safely resolve glob or brace expansion "
                f"{val_tok.raw_text!r} for {opt_label!r}; quote literal "
                "values or pass a single file path.")
    if canonical == "--file":
        if is_dyn:
            if extract_simple_var_name(val_tok) is None:
                return (f"cannot validate dynamic operand "
                        f"{val_tok.raw_text!r} for {opt_label!r}; pass a "
                        "literal path or quoted '\"$VAR\"'.")
            if has_trailing and not is_double_quoted_simple_var(val_tok):
                return (f"unquoted dynamic operand {val_tok.raw_text!r} for "
                        f"{opt_label!r} would shift later operands; quote as "
                        "'\"$VAR\"' or pass a literal path.")
            state.file_args.append(CommitFileArg(val_tok, None, has_trailing))
            return None
        state.file_args.append(
            CommitFileArg(val_tok, val_tok.unquoted_literal_value,
                          has_trailing))
        return None
    if is_dyn:
        return (f"cannot validate dynamic operand {val_tok.raw_text!r} for "
                f"{opt_label!r}; pass a literal value.")
    val = val_tok.unquoted_literal_value
    if canonical == "--message":
        state.messages.append(val or "")
    elif canonical == "--trailer" and val is not None:
        state.trailers.append(val)
    return None


def _record_inline_value(
    canonical: str,
    tok: ShellToken,
    val: str,
    has_trailing: bool,
    state: _CommitParseState,
) -> None:
    """Records an attached `--flag=val` or `-xval` literal value."""
    if canonical == "--message":
        state.messages.append(val)
    elif canonical == "--file":
        state.file_args.append(CommitFileArg(tok, val, has_trailing))
    elif canonical == "--trailer":
        state.trailers.append(val)


def _consume_long_option(
    tok: ShellToken,
    lit: str,
    tokens: Sequence[ShellToken],
    idx: int,
    state: _CommitParseState,
) -> tuple[int, str | None]:
    """Consumes one `--...` option at `idx`; returns `(step, error_or_none)`."""
    head, sep, eq_val = lit.partition("=")
    if head in COMMIT_HELP_LONG_FLAGS and not sep:
        return (1, None)
    resolved = resolve_long_flag_prefix(head, COMMIT_ALL_LONG_FLAGS)
    if resolved is None:
        return (0, f"unrecognized or ambiguous option {head!r}.")
    total = len(tokens)
    if resolved in COMMIT_VALUE_LONG_FLAGS:
        if sep:
            _record_inline_value(resolved, tok, eq_val, idx + 1 < total, state)
            return (1, None)
        if idx + 1 >= total:
            return (0, f"missing operand after {head!r}.")
        err = _record_value_operand(
            resolved, head, tokens[idx + 1], idx + 2 < total, state)
        return (0, err) if err is not None else (2, None)
    if sep and resolved not in COMMIT_OPTIONAL_VALUE_LONG_FLAGS:
        return (0, f"boolean option {resolved!r} does not take '=' value.")
    if resolved == "--amend":
        state.amend = True
    elif resolved == "--no-amend":
        state.amend = False
    elif resolved == "--no-edit":
        state.no_edit = True
    elif resolved == "--edit":
        state.no_edit = False
    elif resolved == "--no-message":
        state.messages.clear()
    elif resolved == "--no-trailer":
        state.trailers.clear()
    # Note: live `git 2.56.1` does NOT clear an earlier `-F`/`--file` on
    # `--no-file`, so keep `state.file_args` intact.
    return (1, None)


def _consume_short_cluster(
    tok: ShellToken,
    lit: str,
    tokens: Sequence[ShellToken],
    idx: int,
    state: _CommitParseState,
) -> tuple[int, str | None]:
    """Consumes one `-...` short cluster at `idx`; returns `(step, err)`."""
    chars, total = lit[1:], len(tokens)
    for pos, ch in enumerate(chars):
        if ch in COMMIT_SHORT_VALUE_CHARS:
            canon = ("--message" if ch == "m" else
                     "--file" if ch == "F" else f"-{ch}")
            rest = chars[pos + 1:]
            if rest:
                _record_inline_value(canon, tok, rest, idx + 1 < total, state)
                return (1, None)
            if idx + 1 >= total:
                return (0, f"missing operand after '-{ch}'.")
            err = _record_value_operand(
                canon, f"-{ch}", tokens[idx + 1], idx + 2 < total, state)
            return (0, err) if err is not None else (2, None)
        if ch in COMMIT_SHORT_OPTIONAL_CHARS:
            return (1, None)
        if ch == "e":
            state.no_edit = False
        elif ch not in COMMIT_SHORT_BOOL_CHARS:
            return (0, f"unrecognized short option '-{ch}' in {lit!r}.")
    return (1, None)


def parse_commit_flag_tokens(
    tokens: Sequence[ShellToken],) -> ParsedCommitFlags:
    """Parses `git commit` sub-tokens strictly; fails closed on dynamic args."""
    state = _CommitParseState()
    idx = 0
    total = len(tokens)
    while idx < total:
        tok = tokens[idx]
        if token_is_dynamic(tok):
            return _fail_flags(
                f"cannot validate dynamic or malformed 'git commit' token "
                f"{tok.raw_text!r}; pass literal options or place pathspecs "
                "after '--'.")
        if tok.has_unquoted_glob or has_unquoted_brace_expansion(tok):
            return _fail_flags(
                f"cannot safely resolve glob or brace expansion token "
                f"{tok.raw_text!r} before '--'; quote literal arguments or "
                "place pathspecs after '--'.")
        lit = tok.unquoted_literal_value or ""
        if lit == "--":
            if any(t.unterminated or t.has_nul_byte for t in tokens[idx + 1:]):
                return _fail_flags(
                    "unterminated or NUL-byte pathspec after '--'.")
            break
        if lit.startswith("--"):
            step, err = _consume_long_option(tok, lit, tokens, idx, state)
        elif lit.startswith("-") and lit != "-":
            step, err = _consume_short_cluster(tok, lit, tokens, idx, state)
        else:
            step, err = 1, None
        if err is not None:
            return _fail_flags(err)
        idx += step
    return ParsedCommitFlags(
        amend=state.amend,
        no_edit=state.no_edit,
        messages=tuple(state.messages),
        file_args=tuple(state.file_args),
        trailers=tuple(state.trailers),
    )


def _is_trailer_paragraph(tail_para: Sequence[str]) -> bool:
    """Matches `git 2.56.1 interpret-trailers` (`trailer.c`) block rules."""
    if not tail_para:
        return False
    trailer_lines = 0
    non_trailer_lines = 0
    has_git_generated = False
    in_folded = False
    for idx, ln in enumerate(tail_para):
        if ln.startswith(_GIT_GENERATED_TRAILER_PREFIXES):
            has_git_generated = True
            trailer_lines += 1
            in_folded = ln.startswith("Signed-off-by: ")
        elif _INTERPRET_TRAILER_LINE_RE.match(ln):
            trailer_lines += 1
            in_folded = True
        elif in_folded and idx > 0 and ln[0] in (" ", "\t") and ln.strip():
            continue
        else:
            non_trailer_lines += 1
            in_folded = False
    if non_trailer_lines == 0:
        return trailer_lines > 0
    return has_git_generated and non_trailer_lines <= 3 * trailer_lines


def append_commit_trailers(msg: str, trailers: Sequence[str]) -> str:
    """Appends normalized `--trailer` lines matching `git 2.56.1` layout."""
    if not trailers:
        return msg
    lines = msg.splitlines()
    # Drop trailing whitespace-only lines so `Bug: 1\n   \n` stays one block.
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return "\n".join(trailers)
    body = "\n".join(lines)
    # Strip leading blank lines (as `git commit` cleanup does) so a lone
    # `prefix: summary` subject never mimics an existing trailer paragraph.
    first_non_blank = next((i for i, ln in enumerate(lines) if ln.strip()), 0)
    content = lines[first_non_blank:]
    has_blank_sep = any(not ln.strip() for ln in content)
    tail_para: list[str] = []
    for ln in reversed(content):
        if not ln.strip():
            break
        tail_para.append(ln)
    tail_para.reverse()
    sep = "\n" if (has_blank_sep and _is_trailer_paragraph(tail_para)) else "\n\n"
    return f"{body}{sep}" + "\n".join(trailers)


def validate_commit_trailers(
    raw_trailers: Sequence[str],
    spec: DialectSpec,
) -> tuple[tuple[str, ...], list[str]]:
    """Checks `--trailer` values against `spec` rules and normalizes lines."""
    errors: list[str] = []
    normalized: list[str] = []
    for text in raw_trailers:
        for line in text.splitlines():
            match = _TRAILER_LINE_RE.match(line)
            if not match:
                continue
            key = match.group(1)
            if key.upper() in spec.forbidden_trailers:
                errors.append(
                    f"--trailer has forbidden trailer '{key.upper()}'.")
            if key.lower() in spec.forbidden_colon_trailers:
                errors.append(f"--trailer has forbidden trailer '{key}:' "
                              f"(not allowed in {spec.display_name} commits).")
        if spec.check_banned_codenames and contains_banned_codename(text):
            errors.append("--trailer contains a restricted hardware codename.")
        stripped = text.strip()
        mf = _TRAILER_LINE_RE.match(stripped)
        if mf and "\n" not in stripped:
            normalized.append(f"{mf.group(1)}: {mf.group(2).strip()}")
        elif stripped:
            normalized.append(stripped)
    return (tuple(normalized), errors)


__all__: Final[tuple[str, ...]] = (
    "CommitFileArg",
    "ParsedCommitFlags",
    "append_commit_trailers",
    "extract_commit_sub_tokens",
    "extract_simple_var_name",
    "is_double_quoted_simple_var",
    "parse_commit_flag_tokens",
    "validate_commit_trailers",
)
