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
"""Layer-3 anti-flake RED/GREEN TDD verifier facade backed by `ProcessRunner`."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from core.process import ProcessRunner, SubprocessRunner
from lib.formal.red_green_argv import (
    CACHE_TEST_RESULTS_FLAG,
    NOCACHE_TEST_RESULTS_FLAG,
    detect_runner_kind,
    inject_nocache_test_results,
    validate_argv_tokens,
)
from lib.formal.red_green_classifier import classify_test_failure
from lib.formal.red_green_flags import (
    MAX_SHELL_WRAP_DEPTH,
    find_flake_masking_flags,
    validate_and_prepare_command,
)
from lib.formal.red_green_pair import RedGreenPairVerdict
from lib.formal.red_green_step import execute_step, validate_cwd, validate_env
from lib.formal.red_green_types import (
    COMMIT_SHA_RE,
    DEFAULT_EXCERPT_MAX_CHARS,
    DEFAULT_RED_GREEN_TIMEOUT_SEC,
    EMPTY_METADATA,
    FailureClassification,
    FailureKind,
    FlagViolation,
    PreparedCommand,
    RedGreenPhase,
    RedGreenStatus,
    RunnerKind,
    SCHEMA_VERSION,
    freeze_metadata,
    gate_error,
    make_bounded_excerpt,
    validate_bool_strict,
    validate_commit_sha,
    validate_max_excerpt_chars,
    validate_timeout_sec,
)
from lib.formal.red_green_verdict import RedGreenVerdict

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

__all__: Final[tuple[str, ...]] = (
    "CACHE_TEST_RESULTS_FLAG",
    "COMMIT_SHA_RE",
    "DEFAULT_EXCERPT_MAX_CHARS",
    "DEFAULT_RED_GREEN_TIMEOUT_SEC",
    "FailureClassification",
    "FailureKind",
    "FlagViolation",
    "MAX_SHELL_WRAP_DEPTH",
    "NOCACHE_TEST_RESULTS_FLAG",
    "PreparedCommand",
    "RedGreenPairVerdict",
    "RedGreenPhase",
    "RedGreenStatus",
    "RedGreenVerdict",
    "RedGreenVerifier",
    "RunnerKind",
    "SCHEMA_VERSION",
    "classify_test_failure",
    "detect_runner_kind",
    "find_flake_masking_flags",
    "inject_nocache_test_results",
    "make_bounded_excerpt",
    "validate_and_prepare_command",
    "validate_argv_tokens",
    "validate_commit_sha",
    "validate_max_excerpt_chars",
    "validate_timeout_sec",
    "verify_green_step",
    "verify_red_green_pair",
    "verify_red_step",
)


def verify_red_step(argv: Sequence[str],
                    *,
                    runner: ProcessRunner | None = None,
                    cwd: str | os.PathLike[str] | None = None,
                    env: Mapping[str, str] | None = None,
                    timeout_sec: float = DEFAULT_RED_GREEN_TIMEOUT_SEC,
                    runner_kind: RunnerKind | None = None,
                    inject_nocache: bool = True,
                    max_excerpt_chars: int = DEFAULT_EXCERPT_MAX_CHARS,
                    commit_sha: str | None = None,
                    metadata: Mapping[str, str] | None = None,
                    strict: bool = False) -> RedGreenVerdict:
    """Runs a RED step expecting a valid non-cached assertion failure."""
    return execute_step(RedGreenPhase.RED,
                        argv,
                        runner=runner,
                        cwd=cwd,
                        env=env,
                        timeout_sec=timeout_sec,
                        runner_kind=runner_kind,
                        inject_nocache=inject_nocache,
                        max_excerpt_chars=max_excerpt_chars,
                        commit_sha=commit_sha,
                        metadata=metadata,
                        strict=strict)


def verify_green_step(argv: Sequence[str],
                      *,
                      runner: ProcessRunner | None = None,
                      cwd: str | os.PathLike[str] | None = None,
                      env: Mapping[str, str] | None = None,
                      timeout_sec: float = DEFAULT_RED_GREEN_TIMEOUT_SEC,
                      runner_kind: RunnerKind | None = None,
                      inject_nocache: bool = True,
                      allow_stress_runs_per_test: bool = False,
                      max_excerpt_chars: int = DEFAULT_EXCERPT_MAX_CHARS,
                      commit_sha: str | None = None,
                      metadata: Mapping[str, str] | None = None,
                      strict: bool = False) -> RedGreenVerdict:
    """Runs a GREEN step expecting clean rc=0 with at least one test run."""
    return execute_step(RedGreenPhase.GREEN,
                        argv,
                        runner=runner,
                        cwd=cwd,
                        env=env,
                        timeout_sec=timeout_sec,
                        runner_kind=runner_kind,
                        inject_nocache=inject_nocache,
                        allow_stress_runs_per_test=allow_stress_runs_per_test,
                        max_excerpt_chars=max_excerpt_chars,
                        commit_sha=commit_sha,
                        metadata=metadata,
                        strict=strict)


def verify_red_green_pair(red_argv: Sequence[str],
                          green_argv: Sequence[str] | None = None,
                          *,
                          runner: ProcessRunner | None = None,
                          red_cwd: str | os.PathLike[str] | None = None,
                          green_cwd: str | os.PathLike[str] | None = None,
                          red_env: Mapping[str, str] | None = None,
                          green_env: Mapping[str, str] | None = None,
                          apply_fix: Callable[[], None] | None = None,
                          timeout_sec: float = DEFAULT_RED_GREEN_TIMEOUT_SEC,
                          runner_kind: RunnerKind | None = None,
                          inject_nocache: bool = True,
                          allow_stress_runs_per_test: bool = False,
                          max_excerpt_chars: int = DEFAULT_EXCERPT_MAX_CHARS,
                          red_commit_sha: str | None = None,
                          green_commit_sha: str | None = None,
                          run_green_on_red_failure: bool = False,
                          metadata: Mapping[str, str] | None = None,
                          strict: bool = False) -> RedGreenPairVerdict:
    """Executes paired RED -> [apply_fix] -> GREEN checks via `ProcessRunner`."""
    validate_commit_sha(red_commit_sha)
    validate_commit_sha(green_commit_sha)
    run_green_flag = validate_bool_strict(run_green_on_red_failure,
                                          "run_green_on_red_failure")
    strict_flag = validate_bool_strict(strict, "strict")
    validate_bool_strict(inject_nocache, "inject_nocache")
    validate_bool_strict(allow_stress_runs_per_test,
                         "allow_stress_runs_per_test")
    if apply_fix is not None and not callable(apply_fix):
        raise gate_error(
            "apply_fix must be callable or None.",
            "Pass a zero-argument callable or None for apply_fix.")
    # Pre-validate GREEN inputs so errors surface BEFORE spawning RED/apply_fix.
    eff_green_argv = red_argv if green_argv is None else green_argv
    eff_green_cwd = red_cwd if green_cwd is None else green_cwd
    eff_green_env = red_env if green_env is None else green_env
    validate_argv_tokens(eff_green_argv)
    validate_cwd(eff_green_cwd)
    validate_env(eff_green_env)
    meta = EMPTY_METADATA if metadata is None else freeze_metadata(metadata)
    red_v = verify_red_step(red_argv,
                            runner=runner,
                            cwd=red_cwd,
                            env=red_env,
                            timeout_sec=timeout_sec,
                            runner_kind=runner_kind,
                            inject_nocache=inject_nocache,
                            max_excerpt_chars=max_excerpt_chars,
                            commit_sha=red_commit_sha,
                            metadata=meta)
    green_v: RedGreenVerdict | None = None
    if red_v.passed or run_green_flag:
        if red_v.passed and apply_fix is not None:
            apply_fix()
        green_v = verify_green_step(
            eff_green_argv,
            runner=runner,
            cwd=eff_green_cwd,
            env=eff_green_env,
            timeout_sec=timeout_sec,
            runner_kind=runner_kind,
            inject_nocache=inject_nocache,
            allow_stress_runs_per_test=allow_stress_runs_per_test,
            max_excerpt_chars=max_excerpt_chars,
            commit_sha=green_commit_sha,
            metadata=meta)
    pair = RedGreenPairVerdict.from_verdicts(red_v, green_v, metadata=meta)
    if strict_flag and not pair.passed:
        fail = red_v if not red_v.passed else green_v
        assert fail is not None
        raise FormalGateError(
            f"RED/GREEN pair failed during {fail.phase.value.upper()} "
            f"({fail.status.value}): {fail.summary}",
            remediation=fail.remediation or "Inspect pair summary.",
            details=pair.to_summary_dict())
    return pair


class RedGreenVerifier:
    """Typed defaults wrapper over injected `ProcessRunner`."""

    def __init__(self,
                 runner: ProcessRunner | None = None,
                 *,
                 timeout_sec: float = DEFAULT_RED_GREEN_TIMEOUT_SEC,
                 max_excerpt_chars: int = DEFAULT_EXCERPT_MAX_CHARS,
                 cwd: str | os.PathLike[str] | None = None,
                 env: Mapping[str, str] | None = None,
                 inject_nocache: bool = True) -> None:
        self._runner: ProcessRunner = (SubprocessRunner()
                                       if runner is None else runner)
        self._timeout = validate_timeout_sec(timeout_sec)
        self._limit = validate_max_excerpt_chars(max_excerpt_chars)
        self._cwd = validate_cwd(cwd)
        raw_env = validate_env(env)
        self._env: Mapping[str, str] | None = (MappingProxyType(raw_env)
                                               if raw_env is not None else None)
        self._nocache = validate_bool_strict(inject_nocache, "inject_nocache")

    @property
    def runner(self) -> ProcessRunner:
        """Configured `ProcessRunner` used for test execution."""
        return self._runner

    @property
    def env(self) -> Mapping[str, str] | None:
        """Read-only default environment mapping (or `None`)."""
        return self._env

    def verify_red(self,
                   argv: Sequence[str],
                   *,
                   cwd: str | os.PathLike[str] | None = None,
                   env: Mapping[str, str] | None = None,
                   timeout_sec: float | None = None,
                   runner_kind: RunnerKind | None = None,
                   inject_nocache: bool | None = None,
                   max_excerpt_chars: int | None = None,
                   commit_sha: str | None = None,
                   metadata: Mapping[str, str] | None = None,
                   strict: bool = False) -> RedGreenVerdict:
        """Runs `verify_red_step` with per-call overridable defaults."""
        return verify_red_step(
            argv,
            runner=self._runner,
            cwd=self._cwd if cwd is None else cwd,
            env=self._env if env is None else env,
            timeout_sec=self._timeout if timeout_sec is None else timeout_sec,
            runner_kind=runner_kind,
            inject_nocache=(self._nocache
                            if inject_nocache is None else inject_nocache),
            max_excerpt_chars=(self._limit if max_excerpt_chars is None else
                               max_excerpt_chars),
            commit_sha=commit_sha,
            metadata=metadata,
            strict=strict)

    def verify_green(self,
                     argv: Sequence[str],
                     *,
                     cwd: str | os.PathLike[str] | None = None,
                     env: Mapping[str, str] | None = None,
                     timeout_sec: float | None = None,
                     runner_kind: RunnerKind | None = None,
                     inject_nocache: bool | None = None,
                     allow_stress_runs_per_test: bool = False,
                     max_excerpt_chars: int | None = None,
                     commit_sha: str | None = None,
                     metadata: Mapping[str, str] | None = None,
                     strict: bool = False) -> RedGreenVerdict:
        """Runs `verify_green_step` with per-call overridable defaults."""
        return verify_green_step(
            argv,
            runner=self._runner,
            cwd=self._cwd if cwd is None else cwd,
            env=self._env if env is None else env,
            timeout_sec=self._timeout if timeout_sec is None else timeout_sec,
            runner_kind=runner_kind,
            inject_nocache=(self._nocache
                            if inject_nocache is None else inject_nocache),
            allow_stress_runs_per_test=allow_stress_runs_per_test,
            max_excerpt_chars=(self._limit if max_excerpt_chars is None else
                               max_excerpt_chars),
            commit_sha=commit_sha,
            metadata=metadata,
            strict=strict)

    def verify_pair(self,
                    red_argv: Sequence[str],
                    green_argv: Sequence[str] | None = None,
                    *,
                    red_cwd: str | os.PathLike[str] | None = None,
                    green_cwd: str | os.PathLike[str] | None = None,
                    red_env: Mapping[str, str] | None = None,
                    green_env: Mapping[str, str] | None = None,
                    apply_fix: Callable[[], None] | None = None,
                    timeout_sec: float | None = None,
                    runner_kind: RunnerKind | None = None,
                    inject_nocache: bool | None = None,
                    allow_stress_runs_per_test: bool = False,
                    max_excerpt_chars: int | None = None,
                    red_commit_sha: str | None = None,
                    green_commit_sha: str | None = None,
                    run_green_on_red_failure: bool = False,
                    metadata: Mapping[str, str] | None = None,
                    strict: bool = False) -> RedGreenPairVerdict:
        """Runs `verify_red_green_pair` with per-call overridable defaults."""
        return verify_red_green_pair(
            red_argv,
            green_argv,
            runner=self._runner,
            red_cwd=self._cwd if red_cwd is None else red_cwd,
            green_cwd=self._cwd if green_cwd is None else green_cwd,
            red_env=self._env if red_env is None else red_env,
            green_env=self._env if green_env is None else green_env,
            apply_fix=apply_fix,
            timeout_sec=self._timeout if timeout_sec is None else timeout_sec,
            runner_kind=runner_kind,
            inject_nocache=(self._nocache
                            if inject_nocache is None else inject_nocache),
            allow_stress_runs_per_test=allow_stress_runs_per_test,
            max_excerpt_chars=(self._limit if max_excerpt_chars is None else
                               max_excerpt_chars),
            red_commit_sha=red_commit_sha,
            green_commit_sha=green_commit_sha,
            run_green_on_red_failure=run_green_on_red_failure,
            metadata=metadata,
            strict=strict)
