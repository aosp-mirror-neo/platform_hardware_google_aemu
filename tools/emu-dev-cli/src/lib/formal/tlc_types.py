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
"""Pure zero-I/O result DTOs for `TlcRunner` and companion verification."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from lib.formal.tlc_ast import TlaModule, TlaOperatorDef
from lib.formal.tlc_cfg import TlcCfgSpec
from lib.formal.tlc_output import (
    TlcActionCoverage,
    TlcParsedOutput,
    TlcViolationKind,
)
from lib.formal.tlc_spec_analysis import (
    DifferentialImpact,
    QuantifierMode,
    SharedEnvParityResult,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class LoadedTlaSpec:
    """Deep-frozen parsed module graph reusing operators/vars across gates."""

    root_module: str
    raw_source: str
    cfg: TlcCfgSpec
    modules: Mapping[str, TlaModule]
    operators: Mapping[str, TlaOperatorDef]
    variables: tuple[str, ...]
    constants: tuple[str, ...]
    assumes: tuple[str, ...]
    init_op: str
    next_op: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "modules",
                           MappingProxyType(dict(self.modules)))
        object.__setattr__(self, "operators",
                           MappingProxyType(dict(self.operators)))
        object.__setattr__(self, "variables", tuple(self.variables))
        object.__setattr__(self, "constants", tuple(self.constants))
        object.__setattr__(self, "assumes", tuple(self.assumes))


@dataclass(frozen=True)
class TlcCoverageCheckResult:
    """Deep-frozen outcome of call-graph-projected `-coverage 1` checks."""

    impacted_count: int
    fast_passed_disjuncts: tuple[str, ...]
    companion_checked_disjuncts: tuple[str, ...]
    deleted_disjunct_checks: tuple[str, ...]
    companion_ran: bool
    quantifier_mode: QuantifierMode
    progress_firings: Mapping[str, int]

    def __post_init__(self) -> None:
        object.__setattr__(self, "fast_passed_disjuncts",
                           tuple(self.fast_passed_disjuncts))
        object.__setattr__(self, "companion_checked_disjuncts",
                           tuple(self.companion_checked_disjuncts))
        object.__setattr__(self, "deleted_disjunct_checks",
                           tuple(self.deleted_disjunct_checks))
        object.__setattr__(self, "progress_firings",
                           MappingProxyType(dict(self.progress_firings)))


@dataclass(frozen=True)
class TlcRunResult:
    """Deep-frozen outcome from a single TLC invocation."""

    passed: bool
    returncode: int
    timed_out: bool
    duration_sec: float
    command: tuple[str, ...]
    stdout: str
    stderr: str
    states_generated: int | None
    distinct_states: int | None
    depth: int | None
    violated_kind: TlcViolationKind | None
    violated_name: str | None
    assert_message: str | None
    coverage: tuple[TlcActionCoverage, ...]
    cfg: TlcCfgSpec
    matched_target: str | None
    all_variables: tuple[str, ...]
    dot_path: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "command", tuple(self.command))
        object.__setattr__(self, "coverage", tuple(self.coverage))
        object.__setattr__(self, "all_variables", tuple(self.all_variables))

    @classmethod
    def from_invocation(
        cls,
        *,
        passed: bool,
        command: Sequence[str],
        duration_sec: float,
        stdout: str,
        stderr: str,
        parsed: TlcParsedOutput,
        cfg: TlcCfgSpec,
        matched_target: str | None,
        all_variables: Sequence[str],
        dot_path: str | None = None,
    ) -> TlcRunResult:
        """Builds a `TlcRunResult` reading exit/timeout status from `parsed`."""
        return cls(
            passed=passed,
            returncode=parsed.returncode,
            timed_out=parsed.timed_out,
            duration_sec=duration_sec,
            command=tuple(command),
            stdout=stdout,
            stderr=stderr,
            states_generated=parsed.states_generated,
            distinct_states=parsed.distinct_states,
            depth=parsed.depth,
            violated_kind=parsed.violated_kind,
            violated_name=parsed.violated_name,
            assert_message=parsed.assert_message,
            coverage=parsed.coverage,
            cfg=cfg,
            matched_target=matched_target,
            all_variables=tuple(all_variables),
            dot_path=dot_path,
        )

    def with_dot_path(self, dot_path: str) -> TlcRunResult:
        """Returns a copy recording the atomically published `.dot` path."""
        return TlcRunResult(
            passed=self.passed,
            returncode=self.returncode,
            timed_out=self.timed_out,
            duration_sec=self.duration_sec,
            command=self.command,
            stdout=self.stdout,
            stderr=self.stderr,
            states_generated=self.states_generated,
            distinct_states=self.distinct_states,
            depth=self.depth,
            violated_kind=self.violated_kind,
            violated_name=self.violated_name,
            assert_message=self.assert_message,
            coverage=self.coverage,
            cfg=self.cfg,
            matched_target=self.matched_target,
            all_variables=self.all_variables,
            dot_path=dot_path,
        )


@dataclass(frozen=True)
class TlcDifferentialResult:
    """Deep-frozen outcome from a differential `Buggy` vs `Fixed` TLC check."""

    passed: bool
    target: str | None
    buggy: TlcRunResult
    fixed: TlcRunResult
    companion: TlcRunResult | None
    impact: DifferentialImpact
    coverage_check: TlcCoverageCheckResult
    env_parity: SharedEnvParityResult | None
