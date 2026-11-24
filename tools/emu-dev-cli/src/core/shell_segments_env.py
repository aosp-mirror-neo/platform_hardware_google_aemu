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
"""Pure zero-I/O `export` / `unset` / `declare` builtin delta parsers.

Internal helper module; downstream callers should import via
`core.shell_segments`. Returns pure immutable `EnvBuiltinDelta` values so this
module holds no mutable reference into `ShellFrameState`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Final

from core.git_argv import MAX_GIT_CONFIG_COUNT
from core.shell_lexer import ShellToken
from core.shell_segments_types import is_tracked_env_var
from core.shell_wrappers import EnvOp, extract_token_assignment

__PURE_ZERO_IO__: Final[bool] = True

_CANON_INDEX_RE: Final[re.Pattern[str]] = re.compile(r"\A(?:0|[1-9][0-9]*)\Z")
_MAX_COUNT_DIGITS: Final[int] = len(str(MAX_GIT_CONFIG_COUNT))


def _is_git_config_key_or_val(upper_name: str) -> bool:
    return (upper_name == "GIT_CONFIG_COUNT" or
            upper_name.startswith("GIT_CONFIG_KEY_") or
            upper_name.startswith("GIT_CONFIG_VALUE_"))


def has_incomplete_git_config_triple(
    env_map: Mapping[str, str],
    dynamic_vars: set[str] | frozenset[str],
) -> bool:
    """Returns True when `GIT_CONFIG_COUNT`/`KEY_i`/`VALUE_i` is incomplete."""
    if any(_is_git_config_key_or_val(v.upper()) for v in dynamic_vars):
        return True
    upper_map: dict[str, str] = {}
    for k, v in env_map.items():
        up = k.upper()
        if up in upper_map and _is_git_config_key_or_val(up):
            return True
        upper_map[up] = v

    key_sufs = {
        k[len("GIT_CONFIG_KEY_"):]
        for k in upper_map
        if k.startswith("GIT_CONFIG_KEY_")
    }
    val_sufs = {
        k[len("GIT_CONFIG_VALUE_"):]
        for k in upper_map
        if k.startswith("GIT_CONFIG_VALUE_")
    }
    if "GIT_CONFIG_COUNT" not in upper_map:
        return bool(key_sufs or val_sufs)
    raw_count = upper_map["GIT_CONFIG_COUNT"]
    if (not _CANON_INDEX_RE.match(raw_count) or
            len(raw_count) > _MAX_COUNT_DIGITS or
            int(raw_count) > MAX_GIT_CONFIG_COUNT):
        return True
    count = int(raw_count)
    for suf in key_sufs | val_sufs:
        if (not _CANON_INDEX_RE.match(suf) or len(suf) > _MAX_COUNT_DIGITS or
                int(suf) >= count):
            return True
    return any(
        str(i) not in key_sufs or str(i) not in val_sufs for i in range(count))


@dataclass(frozen=True, slots=True)
class EnvBuiltinDelta:
    """Immutable side-effect delta emitted by `export` / `declare` / `unset`."""

    set_ops: tuple[EnvOp, ...] = ()
    delete_names: tuple[str, ...] = ()
    bare_dynamic_names: tuple[str, ...] = ()
    sticky_taint: bool = False
    invalidates_home: bool = False


def _is_home_name(name: str) -> bool:
    return name.upper() == "HOME"


def parse_export_builtin(arg_tokens: Sequence[ShellToken]) -> EnvBuiltinDelta:
    """Parses `export` arguments into a pure `EnvBuiltinDelta`."""
    unexport = False
    func_only = False
    idx = 0
    n = len(arg_tokens)
    while idx < n:
        tok = arg_tokens[idx]
        lit = tok.unquoted_literal_value
        if tok.has_dynamic_expansion or lit is None:
            break
        if lit == "--":
            idx += 1
            break
        if not lit.startswith("-") or lit == "-":
            break
        for ch in lit[1:]:
            if ch == "n":
                unexport = True
            elif ch == "f":
                func_only = True
            elif ch != "p":
                return EnvBuiltinDelta(sticky_taint=True, invalidates_home=True)
        idx += 1
    if func_only:
        return EnvBuiltinDelta()

    set_ops: list[EnvOp] = []
    delete_names: list[str] = []
    bare_dynamic: list[str] = []
    sticky = False
    inv_home = False

    for tok in arg_tokens[idx:]:
        env_op = extract_token_assignment(
            tok,
            allow_quoted_name=True,
            allow_append=True,
        )
        if env_op is not None and env_op.name is not None:
            if _is_home_name(env_op.name):
                inv_home = True
            if unexport:
                if is_tracked_env_var(env_op.name):
                    delete_names.append(env_op.name)
            elif is_tracked_env_var(env_op.name):
                set_ops.append(env_op)
            continue
        if tok.has_dynamic_expansion or tok.unquoted_literal_value is None:
            sticky = True
            inv_home = True
            continue
        name = tok.unquoted_literal_value
        if _is_home_name(name):
            inv_home = True
        if is_tracked_env_var(name):
            if unexport:
                delete_names.append(name)
            else:
                bare_dynamic.append(name)
    return EnvBuiltinDelta(
        set_ops=tuple(set_ops),
        delete_names=tuple(delete_names),
        bare_dynamic_names=tuple(bare_dynamic),
        sticky_taint=sticky,
        invalidates_home=inv_home,
    )


def parse_declare_builtin(arg_tokens: Sequence[ShellToken]) -> EnvBuiltinDelta:
    """Parses `declare`/`typeset` arguments into a pure `EnvBuiltinDelta`.

  Tracks assignments even when `-x` is absent because in POSIX/Bash re-declaring
  an already-exported variable preserves its export attribute. Dynamic tokens
  in option position fail closed (`sticky_taint=True`) while still scanning any
  trailing static assignments.
  """
    exporting = False
    unexporting = False
    func_only = False
    sticky = False
    inv_home = False
    idx = 0
    n = len(arg_tokens)
    while idx < n:
        tok = arg_tokens[idx]
        lit = tok.unquoted_literal_value
        if tok.has_dynamic_expansion or lit is None:
            env_op = extract_token_assignment(
                tok,
                allow_quoted_name=True,
                allow_append=True,
            )
            if env_op is None:
                # Dynamic token before `--` may expand to `-x`/`-f`/`VAR=val`.
                sticky = True
                inv_home = True
                idx += 1
                continue
            break
        if lit == "--":
            idx += 1
            break
        if not lit.startswith(("-", "+")) or len(lit) == 1:
            break
        chars = lit[1:]
        if lit.startswith("-"):
            if "f" in chars or "F" in chars:
                func_only = True
            if "x" in chars:
                exporting = True
                unexporting = False
        elif "x" in chars:
            unexporting = True
            exporting = False
        idx += 1
    if func_only:
        return EnvBuiltinDelta(sticky_taint=sticky, invalidates_home=inv_home)

    set_ops: list[EnvOp] = []
    delete_names: list[str] = []
    bare_dynamic: list[str] = []

    for tok in arg_tokens[idx:]:
        env_op = extract_token_assignment(
            tok,
            allow_quoted_name=True,
            allow_append=True,
        )
        if env_op is not None and env_op.name is not None:
            if _is_home_name(env_op.name):
                inv_home = True
            if is_tracked_env_var(env_op.name):
                if unexporting:
                    delete_names.append(env_op.name)
                else:
                    set_ops.append(env_op)
            continue
        if tok.has_dynamic_expansion or tok.unquoted_literal_value is None:
            sticky = True
            inv_home = True
            continue
        name = tok.unquoted_literal_value
        if _is_home_name(name):
            inv_home = True
        if is_tracked_env_var(name):
            if unexporting:
                delete_names.append(name)
            elif exporting:
                bare_dynamic.append(name)
    return EnvBuiltinDelta(
        set_ops=tuple(set_ops),
        delete_names=tuple(delete_names),
        bare_dynamic_names=tuple(bare_dynamic),
        sticky_taint=sticky,
        invalidates_home=inv_home,
    )


def parse_unset_builtin(arg_tokens: Sequence[ShellToken]) -> EnvBuiltinDelta:
    """Parses `unset` arguments into a pure `EnvBuiltinDelta`."""
    func_only = False
    idx = 0
    n = len(arg_tokens)
    while idx < n:
        tok = arg_tokens[idx]
        lit = tok.unquoted_literal_value
        if tok.has_dynamic_expansion or lit is None:
            break
        if lit == "--":
            idx += 1
            break
        if not lit.startswith("-") or lit == "-":
            break
        for ch in lit[1:]:
            if ch == "f":
                func_only = True
            elif ch not in ("v", "n"):
                return EnvBuiltinDelta(sticky_taint=True, invalidates_home=True)
        idx += 1
    if func_only:
        return EnvBuiltinDelta()

    delete_names: list[str] = []
    sticky = False
    inv_home = False
    for tok in arg_tokens[idx:]:
        if tok.has_dynamic_expansion or tok.unquoted_literal_value is None:
            sticky = True
            inv_home = True
            continue
        name = tok.unquoted_literal_value
        if _is_home_name(name):
            inv_home = True
        if is_tracked_env_var(name):
            delete_names.append(name)
    return EnvBuiltinDelta(
        delete_names=tuple(delete_names),
        sticky_taint=sticky,
        invalidates_home=inv_home,
    )
