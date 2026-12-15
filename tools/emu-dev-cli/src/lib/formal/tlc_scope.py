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
"""Pure zero-I/O scope/disjunct immutable value types for TLA+ decomposition."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class LetFrame:
    """One enclosing `LET <defs> IN` scope frame preserving start column."""

    defs: str
    start_col: int = 1


@dataclass(frozen=True)
class ExistentialBinder:
    """One enclosing existential quantifier `\\E p_1, ... \\in S :` binder."""

    params: tuple[str, ...]
    pattern: str
    domain_expr: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", tuple(self.params))


ScopeFrame = LetFrame | ExistentialBinder


@dataclass(frozen=True)
class ScopedActionContext:
    """Enclosing lexical scope frames (`LET`, `\\E`) and `/\\` conjuncts."""

    lets: tuple[str, ...] = ()
    existentials: tuple[ExistentialBinder, ...] = ()
    enclosing_conjuncts: tuple[str, ...] = ()
    frames: tuple[ScopeFrame, ...] = ()
    enclosing_conjunct_cols: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        frames = tuple(self.frames)
        if frames:
            lets = tuple(f.defs for f in frames if isinstance(f, LetFrame))
            exs = tuple(f for f in frames if isinstance(f, ExistentialBinder))
        else:
            lets = tuple(self.lets)
            exs = tuple(self.existentials)
            frames = tuple(LetFrame(lt) for lt in lets) + exs
        conjs = tuple(self.enclosing_conjuncts)
        cols = tuple(self.enclosing_conjunct_cols)
        if len(cols) != len(conjs):
            cols = tuple(1 for _ in conjs)
        object.__setattr__(self, "lets", lets)
        object.__setattr__(self, "existentials", exs)
        object.__setattr__(self, "frames", frames)
        object.__setattr__(self, "enclosing_conjuncts", conjs)
        object.__setattr__(self, "enclosing_conjunct_cols", cols)

    def all_params(self) -> tuple[str, ...]:
        """Returns unique ordered existential parameter names."""
        out: list[str] = []
        for ex in self.existentials:
            for p in ex.params:
                if p not in out:
                    out.append(p)
        return tuple(out)

    def with_frame(self, *new_frames: ScopeFrame) -> ScopedActionContext:
        """Returns a copy appending `new_frames` in outer-to-inner order."""
        return ScopedActionContext(
            enclosing_conjuncts=self.enclosing_conjuncts,
            enclosing_conjunct_cols=self.enclosing_conjunct_cols,
            frames=self.frames + tuple(new_frames),
        )

    def with_conjuncts(
        self,
        texts: tuple[str, ...],
        cols: tuple[int, ...],
    ) -> ScopedActionContext:
        """Returns a copy appending enclosing `/\\` conjunct texts & columns."""
        return ScopedActionContext(
            enclosing_conjuncts=self.enclosing_conjuncts + texts,
            enclosing_conjunct_cols=self.enclosing_conjunct_cols + cols,
            frames=self.frames,
        )


@dataclass(frozen=True)
class ActionDisjunct:
    """One decomposed `Next` sub-action disjunct with enclosing scope context."""

    disjunct_id: str
    name: str | None
    tlc_action_name: str
    body: str
    normalized_body: str
    context: ScopedActionContext
    referenced_ops: frozenset[str]
    mutated_vars: frozenset[str]
    start_line: int
    end_line: int
    is_nested_in_conjunction: bool = False
    body_start_col: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "referenced_ops",
                           frozenset(self.referenced_ops))
        object.__setattr__(self, "mutated_vars", frozenset(self.mutated_vars))
