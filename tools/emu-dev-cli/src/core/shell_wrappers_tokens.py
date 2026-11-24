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
"""Pure zero-I/O token adapter, path normalizer, and assignment splitter.

Internal helper module; downstream callers should import via
`core.shell_wrappers`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from core.shell_lexer import QuoteKind, ShellToken, split_assignment_word
from core.shell_wrappers_specs import (
    ChdirOp,
    ENV_VAR_NAME_RE,
    EnvOp,
    EnvOpKind,
    NormalizedCommandHead,
    WIN_PATH_PREFIX_RE,
    WrapperStep,
)

__PURE_ZERO_IO__: Final[bool] = True

_WIN_EXECUTABLE_EXTS: Final[tuple[str, ...]] = (".exe", ".cmd", ".bat")


@dataclass(frozen=True, slots=True)
class Tok:
    """Normalized adapter wrapping either a `ShellToken` or a bare `str`."""

    raw: str
    literal: str | None
    is_quoted: bool
    has_dynamic: bool
    orig_index: int
    source_token: ShellToken | None = None

    @property
    def display(self) -> str:
        """Returns static literal text when known, else the raw slice."""
        return self.literal if self.literal is not None else self.raw


def adapt_token(item: ShellToken | str, orig_index: int) -> Tok:
    """Converts a `ShellToken` or bare `str` into a lightweight `Tok`."""
    if isinstance(item, ShellToken):
        return Tok(
            raw=item.raw_text,
            literal=item.unquoted_literal_value,
            is_quoted=item.is_quoted,
            has_dynamic=item.has_dynamic_expansion,
            orig_index=orig_index,
            source_token=item,
        )
    text = str(item)
    return Tok(
        raw=text,
        literal=text,
        is_quoted=False,
        has_dynamic=False,
        orig_index=orig_index,
        source_token=None,
    )


def _is_win_drive_raw(tok: Tok) -> bool:
    """Returns True for unquoted Windows paths like `C:\\tools\\repo`."""
    return (not tok.has_dynamic and not tok.raw.startswith(('"', "'")) and
            bool(WIN_PATH_PREFIX_RE.match(tok.raw)))


def effective_path_text(tok: Tok, *, posix: bool) -> str | None:
    """Returns unquoted text preserving `C:\\...` backslashes cross-platform."""
    if tok.has_dynamic:
        return None
    if posix and _is_win_drive_raw(tok):
        return tok.raw
    return tok.literal


def token_path_text(token: ShellToken | str,
                    *,
                    posix: bool = True) -> str | None:
    """Public path-text helper keeping `C:\\...` backslashes cross-platform."""
    return effective_path_text(adapt_token(token, 0), posix=posix)


def normalize_executable_name(
    text: str,
    *,
    raw_text: str | None = None,
    posix: bool = True,
) -> tuple[str, bool]:
    """Returns `(basename_without_win_ext, has_path_prefix)` for paths."""
    candidate = text
    if (posix and raw_text is not None and not raw_text.startswith(
        ('"', "'")) and WIN_PATH_PREFIX_RE.match(raw_text)):
        candidate = raw_text
    sep = max(candidate.rfind("/"), candidate.rfind("\\"))
    has_prefix = sep >= 0
    base = candidate[sep + 1:] if has_prefix else candidate
    low_base = base.lower()
    for ext in _WIN_EXECUTABLE_EXTS:
        if low_base.endswith(ext) and len(base) > len(ext):
            base = base[:-len(ext)]
            break
    return (base, has_prefix)


def extract_raw_filename(path_text: str) -> str:
    """Returns trailing filename keeping extension (e.g. `__main__.py`)."""
    sep = max(path_text.rfind("/"), path_text.rfind("\\"))
    return path_text[sep + 1:] if sep >= 0 else path_text


def _extract_partial_quoted_prefix(src: ShellToken) -> str:
    """Collects static leading prefix inside a token with dynamic suffix."""
    chunks: list[str] = []
    for part in src.parts:
        if part.kind in (QuoteKind.UNQUOTED, QuoteKind.SINGLE, QuoteKind.ANSI_C,
                         QuoteKind.BACKSLASH):
            if part.literal_value is None:
                break
            chunks.append(part.literal_value)
        elif part.kind == QuoteKind.DOUBLE:
            if part.literal_value is not None:
                chunks.append(part.literal_value)
                continue
            if part.raw_text.startswith('"'):
                body = part.raw_text[1:]
                stops = [len(body)]
                for marker in ("$", "`"):
                    idx = body.find(marker)
                    if idx >= 0:
                        stops.append(idx)
                chunks.append(body[:min(stops)])
            break
        else:
            break
    return "".join(chunks)


def parse_env_assignment_tok(
    tok: Tok,
    *,
    allow_quoted_name: bool,
    allow_append: bool | None = None,
    source_wrapper: str = "",
) -> EnvOp | None:
    """Parses `NAME=val` / `NAME+=val` from static or partial-dynamic tokens.

    When `allow_quoted_name` is True (`env`/`sudo`/`export`/`declare` args),
    quoted static words like `"GIT_DIR=/x"` are also recognized. `allow_append`
    defaults to `not allow_quoted_name` (`True` for shell assignments, `False`
    for `env`/`sudo`), and callers for `export`/`declare` pass `True`.
    """
    use_append = (not allow_quoted_name
                  if allow_append is None else bool(allow_append))
    src = tok.source_token
    if src is not None and not allow_quoted_name:
        parsed = split_assignment_word(src)
        if parsed is None:
            return None
        name, is_append, _, lit_val = parsed
        return EnvOp(
            kind=EnvOpKind.APPEND if is_append else EnvOpKind.SET,
            name=name,
            value=lit_val,
            is_dynamic=(lit_val is None),
            raw_text=tok.raw,
            source_wrapper=source_wrapper,
        )
    if tok.literal is not None:
        eq_idx = tok.literal.find("=")
        if eq_idx <= 0:
            return None
        raw_name = tok.literal[:eq_idx]
        is_append = False
        if use_append and raw_name.endswith("+"):
            raw_name = raw_name[:-1]
            is_append = True
        if not ENV_VAR_NAME_RE.match(raw_name):
            return None
        return EnvOp(
            kind=EnvOpKind.APPEND if is_append else EnvOpKind.SET,
            name=raw_name,
            value=tok.literal[eq_idx + 1:],
            is_dynamic=False,
            raw_text=tok.raw,
            source_wrapper=source_wrapper,
        )
    if allow_quoted_name and src is not None and src.parts:
        prefix = _extract_partial_quoted_prefix(src)
        eq_idx = prefix.find("=")
        if eq_idx > 0:
            raw_name = prefix[:eq_idx]
            is_append = False
            if use_append and raw_name.endswith("+"):
                raw_name = raw_name[:-1]
                is_append = True
            if ENV_VAR_NAME_RE.match(raw_name):
                return EnvOp(
                    kind=EnvOpKind.APPEND if is_append else EnvOpKind.SET,
                    name=raw_name,
                    value=None,
                    is_dynamic=True,
                    raw_text=tok.raw,
                    source_wrapper=source_wrapper,
                )
    return None


def extract_token_assignment(
    token: ShellToken | str,
    *,
    allow_quoted_name: bool = False,
    allow_append: bool | None = None,
) -> EnvOp | None:
    """Public helper returning an `EnvOp` if `token` is `NAME[+]=val`."""
    return parse_env_assignment_tok(
        adapt_token(token, 0),
        allow_quoted_name=allow_quoted_name,
        allow_append=allow_append,
    )


@dataclass
class UnwrapState:
    """Mutable accumulator populated during `unwrap_command_prefix`."""

    prefix_keywords: list[str] = field(default_factory=list)
    wrappers: list[WrapperStep] = field(default_factory=list)
    env_ops: list[EnvOp] = field(default_factory=list)
    chdir_ops: list[ChdirOp] = field(default_factory=list)
    wrapped_by_sudo: bool = False
    sudo_user: str | None = None
    sudo_flags: list[str] = field(default_factory=list)
    exec_argv0_override: str | None = None
    is_exec_builtin: bool = False
    clears_env: bool = False
    env_is_tainted: bool = False
    cwd_is_tainted: bool = False
    is_lookup_query: bool = False
    is_indirect_exec: bool = False
    indirect_reasons: list[str] = field(default_factory=list)
    launched_via_python: bool = False
    python_launcher: str | None = None
    python_script_path: str | None = None
    synthetic_head_name: str | None = None
    had_dynamic_operand: bool = False

    def flag_indirect(self, reason: str) -> None:
        self.is_indirect_exec = True
        self.indirect_reasons.append(reason)


def read_next_operand(
    items: Sequence[Tok],
    pos: int,
    wrapper: str,
    opt_label: str,
    st: UnwrapState,
) -> tuple[Tok | None, int]:
    """Reads the next token as a required option operand or fails closed."""
    if pos >= len(items):
        st.flag_indirect(
            f"Missing required operand for {wrapper!r} option {opt_label!r}.")
        return (None, pos)
    operand = items[pos]
    if operand.has_dynamic:
        st.had_dynamic_operand = True
    return (operand, pos + 1)


def consume_inline_assignments_checked(
    items: Sequence[Tok],
    pos: int,
    wrapper: str,
    st: UnwrapState,
    consumed: list[str],
    *,
    saw_double_dash: bool,
) -> tuple[int, bool]:
    """Consumes `NAME=VALUE` args after `env`/`sudo` options with guards.

    Returns `(next_pos, stopped_with_indirect_exec)`. Flags fail-closed on
    unparsed dynamic tokens or suspicious `-`-prefixed tokens right after
    assignments when `--` has not terminated option parsing.
    """
    pos_before = pos
    n = len(items)
    while pos < n:
        tok = items[pos]
        env_op = parse_env_assignment_tok(
            tok,
            allow_quoted_name=True,
            allow_append=False,
            source_wrapper=wrapper,
        )
        if env_op is not None:
            st.env_ops.append(env_op)
            consumed.append(tok.raw)
            pos += 1
            continue
        if tok.has_dynamic or tok.literal is None:
            st.had_dynamic_operand = True
            st.flag_indirect(
                f"Dynamic operand {tok.raw!r} passed to {wrapper!r} may "
                "introduce hidden options or env overrides.")
            return (pos, True)
        break
    if (not saw_double_dash and pos > pos_before and pos < n and
            items[pos].literal is not None and
            items[pos].literal.startswith("-") and items[pos].literal != "-"):
        st.flag_indirect(
            f"Suspicious option-like token {items[pos].literal!r} after "
            f"{wrapper!r} assignments; failing closed.")
        return (pos, True)
    return (pos, False)


def make_command_head(
    tok: Tok,
    *,
    posix: bool,
    canonical_override: str | None = None,
) -> NormalizedCommandHead:
    """Builds a frozen `NormalizedCommandHead` for a resolved token."""
    if tok.has_dynamic or tok.literal is None:
        return NormalizedCommandHead(
            raw_text=tok.raw,
            literal_value=None,
            basename=None,
            canonical_name=None,
            is_quoted=tok.is_quoted,
            has_path_prefix=False,
            has_dynamic_expansion=True,
        )
    text = effective_path_text(tok, posix=posix) or tok.raw
    base, has_prefix = normalize_executable_name(text,
                                                 raw_text=tok.raw,
                                                 posix=posix)
    canon = (canonical_override
             if canonical_override is not None else base.lower())
    return NormalizedCommandHead(
        raw_text=tok.raw,
        literal_value=text,
        basename=base,
        canonical_name=canon,
        is_quoted=tok.is_quoted,
        has_path_prefix=has_prefix,
        has_dynamic_expansion=False,
    )
