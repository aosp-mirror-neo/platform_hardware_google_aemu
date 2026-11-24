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
"""Pure zero-I/O `cd` / `pushd` / `popd` working-directory transition helpers.

Internal helper module; downstream callers should import via
`core.shell_segments`. Computes next immutable `CwdState` snapshots without
holding a mutable reference to `ShellFrameState`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
import re
from typing import Final

from core.git_argv import resolve_pure_path
from core.shell_lexer import GLOB_META_CHARS, ShellToken
from core.shell_wrappers import WIN_PATH_PREFIX_RE, token_path_text

__PURE_ZERO_IO__: Final[bool] = True

_DIRSTACK_OFFSET_RE: Final[re.Pattern[str]] = re.compile(r"\A[+-]\d+\Z")
_CD_BOOL_OPTS: Final[frozenset[str]] = frozenset({"-L", "-P", "-e", "-@"})


@dataclass(frozen=True, slots=True)
class CwdSnapshot:
    """Immutable snapshot of working directory and `pushd`/`popd` stack."""

    cwd: str
    prev_cwd: str | None
    cwd_is_tainted: bool
    last_cwd_was_absolute: bool
    dir_stack: tuple[tuple[str, bool], ...]
    home_dir: str | None
    home_invalidated: bool
    posix: bool


def is_absolute_path_text(raw: str) -> bool:
    """Returns True for unexpanded POSIX `/...` or Windows drive/UNC paths."""
    return raw.startswith("/") or bool(WIN_PATH_PREFIX_RE.match(raw))


def _has_unquoted_glob(tok: ShellToken) -> bool:
    """Returns True if `tok` could glob-expand to multiple directories."""
    return tok.has_unquoted_glob or (not tok.is_quoted and any(
        ch in tok.raw_text for ch in GLOB_META_CHARS))


def _tainted_stack(
    stack: tuple[tuple[str, bool], ...],) -> tuple[tuple[str, bool], ...]:
    return tuple((p, True) for p, _ in stack)


def step_cd_builtin(
    snap: CwdSnapshot,
    arg_tokens: Sequence[ShellToken],
    *,
    conditional: bool = False,
) -> CwdSnapshot:
    """Returns the next `CwdSnapshot` after executing `cd`."""
    idx, n = 0, len(arg_tokens)
    while idx < n:
        tok = arg_tokens[idx]
        lit = tok.unquoted_literal_value
        if tok.has_dynamic_expansion or lit is None:
            break
        if lit == "--":
            idx += 1
            break
        if lit in _CD_BOOL_OPTS:
            idx += 1
            continue
        if lit.startswith("-") and lit != "-":
            return replace(snap, cwd_is_tainted=True)
        break
    rest = arg_tokens[idx:]
    if not rest:
        if snap.home_dir is not None and not snap.home_invalidated:
            return replace(
                snap,
                prev_cwd=snap.cwd,
                cwd=resolve_pure_path(snap.home_dir),
                last_cwd_was_absolute=True,
                cwd_is_tainted=conditional,
            )
        return replace(snap, cwd_is_tainted=True)
    if len(rest) > 1:
        return replace(snap, cwd_is_tainted=True)
    target = rest[0]
    t_text = token_path_text(target, posix=snap.posix)
    if (target.has_dynamic_expansion or not t_text or target.has_tilde_prefix or
            _has_unquoted_glob(target)):
        return replace(snap, cwd_is_tainted=True)
    if t_text == "-":
        next_cwd = snap.prev_cwd if snap.prev_cwd is not None else snap.cwd
        next_prev = snap.cwd if snap.prev_cwd is not None else snap.prev_cwd
        return replace(
            snap,
            cwd=next_cwd,
            prev_cwd=next_prev,
            last_cwd_was_absolute=False,
            cwd_is_tainted=True,
        )
    is_abs = is_absolute_path_text(t_text)
    next_cwd = resolve_pure_path(snap.cwd, t_text)
    if is_abs:
        next_taint = conditional or False
    else:
        next_taint = snap.cwd_is_tainted or conditional
    return replace(
        snap,
        prev_cwd=snap.cwd,
        cwd=next_cwd,
        last_cwd_was_absolute=is_abs,
        cwd_is_tainted=next_taint,
    )


def step_pushd_builtin(
    snap: CwdSnapshot,
    arg_tokens: Sequence[ShellToken],
    *,
    conditional: bool = False,
) -> CwdSnapshot:
    """Returns the next `CwdSnapshot` after executing `pushd`."""
    no_rotate, idx, n = False, 0, len(arg_tokens)
    while idx < n:
        tok = arg_tokens[idx]
        lit = tok.unquoted_literal_value
        if tok.has_dynamic_expansion or lit is None:
            break
        if lit == "--":
            idx += 1
            break
        if lit == "-n":
            no_rotate = True
            idx += 1
            continue
        if lit.startswith("-") and not _DIRSTACK_OFFSET_RE.match(lit):
            return replace(
                snap,
                dir_stack=_tainted_stack(snap.dir_stack),
                cwd_is_tainted=True,
            )
        break
    rest = arg_tokens[idx:]
    if not rest:
        if not snap.dir_stack:
            return replace(snap, cwd_is_tainted=True)
        if no_rotate:
            return snap
        top_cwd, top_taint = snap.dir_stack[-1]
        new_stack = (
            *snap.dir_stack[:-1],
            (snap.cwd, snap.cwd_is_tainted or conditional),
        )
        return replace(
            snap,
            prev_cwd=snap.cwd,
            cwd=top_cwd,
            dir_stack=new_stack,
            cwd_is_tainted=top_taint or conditional,
            last_cwd_was_absolute=False,
        )
    if len(rest) > 1:
        return replace(
            snap,
            dir_stack=_tainted_stack(snap.dir_stack),
            cwd_is_tainted=True,
        )
    target = rest[0]
    t_text = token_path_text(target, posix=snap.posix)
    if (target.has_dynamic_expansion or not t_text or target.has_tilde_prefix or
            _has_unquoted_glob(target) or _DIRSTACK_OFFSET_RE.match(t_text)):
        return replace(
            snap,
            dir_stack=_tainted_stack(snap.dir_stack),
            cwd_is_tainted=True,
        )
    is_abs = is_absolute_path_text(t_text)
    if no_rotate:
        entry_taint = (False if is_abs else snap.cwd_is_tainted) or conditional
        pushed = (resolve_pure_path(snap.cwd, t_text), entry_taint)
        return replace(snap, dir_stack=(*snap.dir_stack, pushed))
    new_stack = (
        *snap.dir_stack,
        (snap.cwd, snap.cwd_is_tainted or conditional),
    )
    next_taint = conditional if is_abs else (snap.cwd_is_tainted or conditional)
    return replace(
        snap,
        prev_cwd=snap.cwd,
        cwd=resolve_pure_path(snap.cwd, t_text),
        dir_stack=new_stack,
        last_cwd_was_absolute=is_abs,
        cwd_is_tainted=next_taint,
    )


def step_popd_builtin(
    snap: CwdSnapshot,
    arg_tokens: Sequence[ShellToken],
    *,
    conditional: bool = False,
) -> CwdSnapshot:
    """Returns the next `CwdSnapshot` after executing `popd`."""
    no_cd, idx, n = False, 0, len(arg_tokens)
    while idx < n:
        tok = arg_tokens[idx]
        lit = tok.unquoted_literal_value
        if tok.has_dynamic_expansion or lit is None:
            break
        if lit == "--":
            idx += 1
            break
        if lit == "-n":
            no_cd = True
            idx += 1
            continue
        return replace(
            snap,
            dir_stack=_tainted_stack(snap.dir_stack),
            cwd_is_tainted=True,
        )
    if idx < n or not snap.dir_stack:
        return replace(
            snap,
            dir_stack=_tainted_stack(snap.dir_stack),
            cwd_is_tainted=True,
        )
    top_cwd, top_taint = snap.dir_stack[-1]
    rest_stack = snap.dir_stack[:-1]
    if no_cd:
        return replace(snap, dir_stack=rest_stack)
    return replace(
        snap,
        prev_cwd=snap.cwd,
        cwd=top_cwd,
        dir_stack=rest_stack,
        cwd_is_tainted=top_taint or conditional,
        last_cwd_was_absolute=False,
    )
