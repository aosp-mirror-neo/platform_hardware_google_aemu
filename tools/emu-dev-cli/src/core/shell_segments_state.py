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
"""Pure zero-I/O frame-scoped `cwd` and security-env state machine.

Internal helper module; downstream callers should import via
`core.shell_segments`. Models subshell `(...)` / function-body forks,
brace-group `{ ... }` sharing, `cd`/`pushd`/`popd`/`cd -`/`env -C`,
`env -i`/`env -u`/`exec -c`, monotonic branch joins, and function summaries.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from core.git_argv import resolve_pure_path
from core.shell_lexer import FrameEvent, FrameEventKind, ShellToken
from core.shell_segments_cwd import (
    CwdSnapshot,
    is_absolute_path_text,
    step_cd_builtin,
    step_popd_builtin,
    step_pushd_builtin,
)
from core.shell_segments_env import (
    EnvBuiltinDelta,
    has_incomplete_git_config_triple,
    parse_declare_builtin,
    parse_export_builtin,
    parse_unset_builtin,
)
from core.shell_segments_types import is_git_env_var, is_tracked_env_var
from core.shell_wrappers import ChdirOp, EnvOp, EnvOpKind

__PURE_ZERO_IO__: Final[bool] = True

_FUNC_CWD_SENTINEL: Final[str] = "\x00__FUNC_BASE_CWD__"


@dataclass(frozen=True)
class FuncSideEffects:
    """Conservative side-effect summary captured across a function body."""

    mutates_cwd: bool = False
    absolute_cwd: str | None = None
    taints_cwd: bool = False
    set_env: Mapping[str,
                     str] = field(default_factory=lambda: MappingProxyType({}))
    unset_env: frozenset[str] = frozenset()
    dyn_env: frozenset[str] = frozenset()
    sticky_env_taint: bool = False
    invalidates_home: bool = False


def summarize_func_effects(tracker: ShellFrameState) -> FuncSideEffects:
    """Summarizes mutations recorded on an isolated clean function tracker."""
    mut_cwd = (tracker.cwd != _FUNC_CWD_SENTINEL or tracker.cwd_is_tainted or
               bool(tracker.dir_stack))
    taints_cwd = mut_cwd and (tracker.cwd_is_tainted or bool(tracker.dir_stack)
                              or not tracker.last_cwd_was_absolute)
    abs_cwd = (tracker.cwd if
               (tracker.cwd != _FUNC_CWD_SENTINEL and
                tracker.last_cwd_was_absolute and not taints_cwd) else None)
    return FuncSideEffects(
        mutates_cwd=mut_cwd,
        absolute_cwd=abs_cwd,
        taints_cwd=taints_cwd,
        set_env=MappingProxyType(dict(tracker.env_overrides)),
        unset_env=frozenset(tracker.deleted_env),
        dyn_env=frozenset(tracker.env_dynamic),
        sticky_env_taint=tracker.sticky_env_taint,
        invalidates_home=tracker.home_invalidated,
    )


@dataclass
class ShellFrameState:
    """Mutable working state for one shell execution frame (`cwd` & `env`)."""

    cwd: str
    home_dir: str | None = None
    home_invalidated: bool = False
    prev_cwd: str | None = None
    cwd_is_tainted: bool = False
    last_cwd_was_absolute: bool = False
    dir_stack: list[tuple[str, bool]] = field(default_factory=list)
    env_overrides: dict[str, str] = field(default_factory=dict)
    env_dynamic: set[str] = field(default_factory=set)
    deleted_env: set[str] = field(default_factory=set)
    track_deletions: bool = False
    sticky_env_taint: bool = False
    in_sudo: bool = False
    sudo_user: str | None = None
    posix: bool = True

    @classmethod
    def new_func_tracker(cls, *, posix: bool) -> ShellFrameState:
        """Creates an isolated clean baseline tracker for a function body."""
        return cls(cwd=_FUNC_CWD_SENTINEL, posix=posix, track_deletions=True)

    def clone(self) -> ShellFrameState:
        """Creates an independent copy for subshells and substitutions."""
        return ShellFrameState(
            cwd=self.cwd,
            home_dir=self.home_dir,
            home_invalidated=self.home_invalidated,
            prev_cwd=self.prev_cwd,
            cwd_is_tainted=self.cwd_is_tainted,
            last_cwd_was_absolute=self.last_cwd_was_absolute,
            dir_stack=list(self.dir_stack),
            env_overrides=dict(self.env_overrides),
            env_dynamic=set(self.env_dynamic),
            deleted_env=set(self.deleted_env),
            track_deletions=self.track_deletions,
            sticky_env_taint=self.sticky_env_taint,
            in_sudo=self.in_sudo,
            sudo_user=self.sudo_user,
            posix=self.posix,
        )

    @property
    def is_env_tainted(self) -> bool:
        """Computes live taint over sticky taint, dynamic vars, and triples."""
        return (self.sticky_env_taint or
                bool(self.env_dynamic) or has_incomplete_git_config_triple(
                    self.env_overrides, self.env_dynamic))

    def _cwd_snapshot(self) -> CwdSnapshot:
        return CwdSnapshot(
            cwd=self.cwd,
            prev_cwd=self.prev_cwd,
            cwd_is_tainted=self.cwd_is_tainted,
            last_cwd_was_absolute=self.last_cwd_was_absolute,
            dir_stack=tuple(self.dir_stack),
            home_dir=self.home_dir,
            home_invalidated=self.home_invalidated,
            posix=self.posix,
        )

    def _apply_cwd_snapshot(self, snap: CwdSnapshot) -> None:
        self.cwd = snap.cwd
        self.prev_cwd = snap.prev_cwd
        self.cwd_is_tainted = snap.cwd_is_tainted
        self.last_cwd_was_absolute = snap.last_cwd_was_absolute
        self.dir_stack = list(snap.dir_stack)

    def invalidate_home(self) -> None:
        self.home_dir = None
        self.home_invalidated = True

    def _discard_deleted_key(self, name: str) -> None:
        if not self.deleted_env:
            return
        if self.posix:
            self.deleted_env.discard(name)
            return
        up = name.upper()
        for k in [k for k in self.deleted_env if k.upper() == up]:
            self.deleted_env.discard(k)

    def delete_var_keys(self,
                        name: str,
                        *,
                        record_deletion: bool = True) -> None:
        """Removes `name` (case-folded when `posix=False`) from env state."""
        if self.posix:
            self.env_overrides.pop(name, None)
            self.env_dynamic.discard(name)
        else:
            up = name.upper()
            for k in [k for k in self.env_overrides if k.upper() == up]:
                del self.env_overrides[k]
            for k in [k for k in self.env_dynamic if k.upper() == up]:
                self.env_dynamic.discard(k)
        if record_deletion and self.track_deletions and is_tracked_env_var(
                name):
            self._discard_deleted_key(name)
            self.deleted_env.add(name)

    def lookup_literal(self, name: str) -> str | None:
        """Looks up tracked literal value for `name` if currently bound."""
        if self.posix:
            return self.env_overrides.get(name)
        up = name.upper()
        for k, v in self.env_overrides.items():
            if k.upper() == up:
                return v
        return None

    def _has_dynamic_key(self, name: str) -> bool:
        if self.posix:
            return name in self.env_dynamic
        up = name.upper()
        return any(k.upper() == up for k in self.env_dynamic)

    def set_tracked_var(
        self,
        name: str,
        value: str | None,
        *,
        is_append: bool = False,
        is_dynamic: bool = False,
        conditional: bool = False,
    ) -> None:
        """Applies one `NAME=val` or `NAME+=val` if `name` is tracked."""
        if name.upper() == "HOME":
            self.invalidate_home()
            return
        if not is_tracked_env_var(name):
            return
        existing = self.lookup_literal(name)
        if is_dynamic or value is None:
            if not conditional or existing is None:
                self.delete_var_keys(name, record_deletion=False)
            self.env_dynamic.add(name)
            return
        if is_append:
            if existing is None or self._has_dynamic_key(name):
                self.delete_var_keys(name, record_deletion=False)
                self.env_dynamic.add(name)
                return
            self.delete_var_keys(name, record_deletion=False)
            self.env_overrides[name] = existing + value
        else:
            self.delete_var_keys(name, record_deletion=False)
            self.env_overrides[name] = value
        if conditional:
            self.env_dynamic.add(name)
        else:
            self._discard_deleted_key(name)

    def apply_env_ops(
        self,
        ops: Sequence[EnvOp],
        *,
        conditional: bool = False,
    ) -> None:
        """Applies ordered `clear` / `unset` / `set` / `append` operations."""
        for op in ops:
            if op.kind == EnvOpKind.CLEAR:
                self.env_overrides.clear()
                self.env_dynamic.clear()
                self.deleted_env.clear()
                self.sticky_env_taint = False
                self.invalidate_home()
            elif op.kind == EnvOpKind.UNSET:
                if op.is_dynamic or not op.name:
                    self.sticky_env_taint = True
                    self.invalidate_home()
                elif op.name.upper() == "HOME":
                    self.invalidate_home()
                elif is_tracked_env_var(op.name):
                    self.delete_var_keys(op.name)
            elif op.name is not None:
                self.set_tracked_var(
                    op.name,
                    op.value,
                    is_append=(op.kind == EnvOpKind.APPEND),
                    is_dynamic=op.is_dynamic,
                    conditional=conditional,
                )

    def apply_env_delta(
        self,
        delta: EnvBuiltinDelta,
        *,
        conditional: bool = False,
    ) -> None:
        """Applies a pure `EnvBuiltinDelta` monotonically under branches."""
        if delta.invalidates_home:
            self.invalidate_home()
        if delta.sticky_taint:
            self.sticky_env_taint = True
        for op in delta.set_ops:
            if op.name is not None:
                self.set_tracked_var(
                    op.name,
                    op.value,
                    is_append=(op.kind == EnvOpKind.APPEND),
                    is_dynamic=op.is_dynamic,
                    conditional=conditional,
                )
        for name in delta.delete_names:
            if conditional:
                if (self.track_deletions or
                        self.lookup_literal(name) is not None or
                        self._has_dynamic_key(name)):
                    self.env_dynamic.add(name)
            else:
                self.delete_var_keys(name)
        for name in delta.bare_dynamic_names:
            if self.lookup_literal(name) is None:
                self.env_dynamic.add(name)

    def join_monotonic(self, baseline: ShellFrameState) -> None:
        """Conservatively joins `baseline` (untaken branch) into `self`."""
        if baseline.home_dir != self.home_dir or baseline.home_invalidated:
            self.invalidate_home()
        if baseline.cwd != self.cwd or baseline.cwd_is_tainted:
            self.cwd_is_tainted = True
        if baseline.dir_stack != self.dir_stack:
            self.dir_stack = [(p, True) for p, _ in self.dir_stack]
            self.cwd_is_tainted = True
        if baseline.sticky_env_taint:
            self.sticky_env_taint = True
        self.env_dynamic |= baseline.env_dynamic
        for k, v in baseline.env_overrides.items():
            cur = self.lookup_literal(k)
            if cur is None:
                self.env_overrides[k] = v
                self.env_dynamic.add(k)
            elif cur != v:
                self.env_dynamic.add(k)
        for k in tuple(self.env_overrides):
            if baseline.lookup_literal(k) is None:
                self.env_dynamic.add(k)
        if self.track_deletions:
            base_keys = (baseline.deleted_env if self.posix else
                         {k.upper() for k in baseline.deleted_env})
            self_keys = (self.deleted_env if self.posix else
                         {k.upper() for k in self.deleted_env})
            for k in self.deleted_env:
                if (k if self.posix else k.upper()) not in base_keys:
                    self.env_dynamic.add(k)
            for k in baseline.deleted_env:
                if (k if self.posix else k.upper()) not in self_keys:
                    self.env_dynamic.add(k)
            self.deleted_env = {
                k for k in self.deleted_env
                if (k if self.posix else k.upper()) in base_keys
            }

    def apply_func_effects(
        self,
        fx: FuncSideEffects,
        *,
        conditional: bool = False,
    ) -> None:
        """Propagates a local shell function's captured side effects."""
        if fx.invalidates_home:
            self.invalidate_home()
        if fx.sticky_env_taint:
            self.sticky_env_taint = True
        for k in fx.unset_env:
            if conditional:
                if (self.track_deletions or
                        self.lookup_literal(k) is not None or
                        self._has_dynamic_key(k)):
                    self.env_dynamic.add(k)
            elif (self.track_deletions or self.lookup_literal(k) is not None or
                  self._has_dynamic_key(k)):
                self.delete_var_keys(k)
        for k, v in fx.set_env.items():
            self.set_tracked_var(k, v, conditional=conditional)
        self.env_dynamic |= fx.dyn_env
        if fx.mutates_cwd:
            if fx.absolute_cwd is not None:
                self.prev_cwd = self.cwd
                self.cwd = fx.absolute_cwd
            if (fx.absolute_cwd is not None and not fx.taints_cwd and
                    not conditional):
                self.cwd_is_tainted = False
                self.last_cwd_was_absolute = True
            else:
                self.cwd_is_tainted = True

    def apply_chdir_ops(self, ops: Sequence[ChdirOp]) -> None:
        """Applies command-scoped `env -C` and `sudo -D` directory changes."""
        for ch_op in ops:
            if ch_op.is_dynamic or not ch_op.path:
                self.cwd_is_tainted = True
                continue
            self.cwd = resolve_pure_path(self.cwd, ch_op.path)
            if is_absolute_path_text(ch_op.path):
                self.cwd_is_tainted = ch_op.taints_cwd
            elif ch_op.taints_cwd:
                self.cwd_is_tainted = True

    def git_env_subset(self) -> dict[str, str]:
        """Returns tracked literal `GIT_*` overrides for `parse_git_argv`."""
        return {
            k: v for k, v in self.env_overrides.items() if is_git_env_var(k)
        }

    def apply_cd_builtin(self,
                         arg_tokens: Sequence[ShellToken],
                         *,
                         conditional: bool = False) -> None:
        self._apply_cwd_snapshot(
            step_cd_builtin(self._cwd_snapshot(),
                            arg_tokens,
                            conditional=conditional))

    def apply_pushd_builtin(self,
                            arg_tokens: Sequence[ShellToken],
                            *,
                            conditional: bool = False) -> None:
        self._apply_cwd_snapshot(
            step_pushd_builtin(self._cwd_snapshot(),
                               arg_tokens,
                               conditional=conditional))

    def apply_popd_builtin(self,
                           arg_tokens: Sequence[ShellToken],
                           *,
                           conditional: bool = False) -> None:
        self._apply_cwd_snapshot(
            step_popd_builtin(self._cwd_snapshot(),
                              arg_tokens,
                              conditional=conditional))

    def apply_export_builtin(self,
                             arg_tokens: Sequence[ShellToken],
                             *,
                             conditional: bool = False) -> None:
        self.apply_env_delta(parse_export_builtin(arg_tokens),
                             conditional=conditional)

    def apply_declare_builtin(self,
                              arg_tokens: Sequence[ShellToken],
                              *,
                              conditional: bool = False) -> None:
        self.apply_env_delta(parse_declare_builtin(arg_tokens),
                             conditional=conditional)

    def apply_unset_builtin(self,
                            arg_tokens: Sequence[ShellToken],
                            *,
                            conditional: bool = False) -> None:
        self.apply_env_delta(parse_unset_builtin(arg_tokens),
                             conditional=conditional)


def apply_frame_events(
    stack: list[tuple[str, ShellFrameState, str | None,
                      ShellFrameState | None]],
    events: Sequence[FrameEvent],
    func_summaries: dict[str, FuncSideEffects],
) -> None:
    """Applies typed `FrameEvent` transitions and records function summaries."""
    for ev in events:
        kind = ev.kind
        if kind == FrameEventKind.PUSH_SUBSHELL:
            _, cur_frame, _, cur_tracker = stack[-1]
            stack.append((
                "subshell",
                cur_frame.clone(),
                None,
                cur_tracker.clone() if cur_tracker is not None else None,
            ))
        elif kind == FrameEventKind.POP_SUBSHELL:
            if len(stack) > 1 and stack[-1][0] == "subshell":
                stack.pop()
        elif kind == FrameEventKind.ENTER_FUNC:
            cur_frame = stack[-1][1]
            stack.append((
                "func",
                cur_frame.clone(),
                ev.name,
                ShellFrameState.new_func_tracker(posix=cur_frame.posix),
            ))
        elif kind == FrameEventKind.EXIT_FUNC:
            if len(stack) > 1 and stack[-1][0] == "func":
                _, _, fname, tracker = stack.pop()
                if fname and tracker is not None:
                    func_summaries[fname] = summarize_func_effects(tracker)
