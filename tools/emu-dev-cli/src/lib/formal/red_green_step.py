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
"""`ProcessRunner`-backed single-step executor for RED/GREEN TDD checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import os
from typing import Final

from core.errors import (FormalGateError, SubprocessError,
                         redact_sensitive_text)
from core.process import ProcessResult, ProcessRunner, SubprocessRunner
from lib.formal.red_green_classifier import classify_test_failure
from lib.formal.red_green_flags import validate_and_prepare_command
from lib.formal.red_green_types import (
    COLLECTION_FAILURE_KINDS,
    DEFAULT_EXCERPT_MAX_CHARS,
    DEFAULT_RED_GREEN_TIMEOUT_SEC,
    EMPTY_METADATA,
    FailureClassification,
    FailureKind,
    RedGreenPhase,
    RedGreenStatus,
    RunnerKind,
    ensure_utf8_scalar,
    freeze_metadata,
    gate_error,
    make_bounded_excerpt,
    sanitize_output_text,
    validate_bool_strict,
    validate_commit_sha,
    validate_max_excerpt_chars,
    validate_timeout_sec,
)
from lib.formal.red_green_verdict import RedGreenVerdict

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)


def validate_cwd(cwd: str | os.PathLike[str] | None) -> str | None:
    """Validates optional `cwd` as a UTF-8 scalar path without NUL bytes."""
    if cwd is None:
        return None
    try:
        raw = os.fspath(cwd)
    except TypeError as exc:
        raise gate_error(
            f"cwd must be str or PathLike[str], got {type(cwd).__name__}.",
            "Pass a UTF-8 directory path string or pathlib.Path.") from exc
    if not isinstance(raw, str):
        raise gate_error(f"cwd must resolve to str, got {type(raw).__name__}.",
                         "Pass a UTF-8 directory path string or pathlib.Path.")
    if "\x00" in raw or not raw.strip():
        raise gate_error("cwd must be a non-empty path without NUL bytes.",
                         "Provide a valid working directory path or None.")
    return ensure_utf8_scalar(raw, "cwd")


def validate_env(env: Mapping[str, str] | None) -> dict[str, str] | None:
    """Validates optional environment dict (`str` keys/values, no `=`/NUL)."""
    if env is None:
        return None
    if not isinstance(env, Mapping):
        raise gate_error("env must be a string-to-string mapping or None.",
                         "Pass a dict[str, str] for env overrides.")
    cleaned: dict[str, str] = {}
    for key, val in env.items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise gate_error(
                "env keys and values must both be str.",
                "Ensure every env entry uses str keys and values.")
        if "\x00" in key or not key or "=" in key:
            raise gate_error(
                "env keys must be non-empty and free of NUL and '='.",
                "Remove empty keys, '=', or NUL bytes from env keys.")
        ensure_utf8_scalar(key, "env key")
        if "\x00" in val:
            raise gate_error(f"env value for {key!r} contains a NUL byte.",
                             "Remove NUL bytes from env values.")
        ensure_utf8_scalar(val, "env value")
        cleaned[key] = val
    return cleaned


def _remediation_for(phase: RedGreenPhase, status: RedGreenStatus,
                     cls: FailureClassification) -> str:
    if status in (RedGreenStatus.RED_CONFIRMED, RedGreenStatus.GREEN_CONFIRMED):
        return ""
    if status is RedGreenStatus.TIMEOUT:
        return "Increase timeout_sec or narrow the test scope."
    if status is RedGreenStatus.UNEXPECTED_PASS:
        return "RED check must fail on an assertion before applying the fix."
    if status is RedGreenStatus.COLLECTION_ERROR:
        if cls.kind is FailureKind.NO_TESTS_FOUND:
            return "Confirm the test target/filter matches at least one test."
        return f"Fix the {cls.kind.value} error so the test runs cleanly."
    if status is RedGreenStatus.UNEXPECTED_FAIL:
        return "Inspect stdout/stderr excerpts and fix the failing assertion."
    if phase is RedGreenPhase.RED and cls.kind is FailureKind.UNKNOWN_FAILURE:
        return "Re-run with verbose output (e.g. --test_output=errors)."
    if cls.matched_rule in ("bazel_cached_pass", "go_cached_pass"):
        return "Disable test caching (--nocache_test_results or -count=1)."
    return "Inspect build/environment error output before re-running."


def _map_status(phase: RedGreenPhase,
                cls: FailureClassification) -> RedGreenStatus:
    if cls.kind is FailureKind.TIMEOUT:
        return RedGreenStatus.TIMEOUT
    if cls.kind is FailureKind.PASSED:
        return (RedGreenStatus.UNEXPECTED_PASS if phase is RedGreenPhase.RED
                else RedGreenStatus.GREEN_CONFIRMED)
    if cls.kind in COLLECTION_FAILURE_KINDS:
        return RedGreenStatus.COLLECTION_ERROR
    if cls.kind is FailureKind.ASSERTION_FAILURE:
        return (RedGreenStatus.RED_CONFIRMED if phase is RedGreenPhase.RED else
                RedGreenStatus.UNEXPECTED_FAIL)
    if cls.kind is FailureKind.UNKNOWN_FAILURE and phase is RedGreenPhase.GREEN:
        return RedGreenStatus.UNEXPECTED_FAIL
    return RedGreenStatus.INFRA_CRASH


def _maybe_raise(verdict: RedGreenVerdict, strict: bool) -> RedGreenVerdict:
    if strict and not verdict.passed:
        raise FormalGateError(
            f"{verdict.phase.value.upper()} verification failed "
            f"({verdict.status.value}): {verdict.summary}",
            remediation=verdict.remediation or "Inspect the verdict summary.",
            details=verdict.to_summary_dict())
    return verdict


def execute_step(phase: RedGreenPhase,
                 argv: Sequence[str],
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
    """Validates inputs, executes `argv` via `ProcessRunner`, returns verdict."""
    strict_flag = validate_bool_strict(strict, "strict")
    timeout = validate_timeout_sec(timeout_sec)
    limit = validate_max_excerpt_chars(max_excerpt_chars)
    sha = validate_commit_sha(commit_sha)
    cwd_s, env_d = validate_cwd(cwd), validate_env(env)
    meta = EMPTY_METADATA if metadata is None else freeze_metadata(metadata)
    prep = validate_and_prepare_command(
        argv,
        runner_kind=runner_kind,
        inject_nocache=inject_nocache,
        reject_flake_flags=False,
        allow_stress_runs_per_test=allow_stress_runs_per_test)
    if not prep.is_clean:
        rej = frozenset(v.flag for v in prep.violations)
        summary = f"Rejected flake-masking flag(s): {', '.join(sorted(rej))}."
        return _maybe_raise(
            RedGreenVerdict(phase=phase,
                            status=RedGreenStatus.FLAKE_FLAG_REJECTED,
                            passed=False,
                            runner_kind=prep.runner_kind,
                            original_argv=prep.original_argv,
                            effective_argv=prep.effective_argv,
                            injected_flags=prep.injected_flags,
                            rejected_flags=rej,
                            violations=prep.violations,
                            commit_sha=sha,
                            remediation=prep.violations[0].remediation,
                            summary=summary,
                            metadata=meta), strict_flag)
    active = SubprocessRunner() if runner is None else runner
    try:
        res: ProcessResult = active.run(prep.effective_argv,
                                        cwd=cwd_s,
                                        env=env_d,
                                        timeout_sec=timeout,
                                        check=False,
                                        kill_process_group=True)
    except (OSError, SubprocessError) as exc:
        err = sanitize_output_text(redact_sensitive_text(str(exc)))
        return _maybe_raise(
            RedGreenVerdict(
                phase=phase,
                status=RedGreenStatus.INFRA_CRASH,
                passed=False,
                runner_kind=prep.runner_kind,
                original_argv=prep.original_argv,
                effective_argv=prep.effective_argv,
                injected_flags=prep.injected_flags,
                failure_kind=FailureKind.INFRA_CRASH,
                matched_rule="runner_exception",
                stderr_excerpt=make_bounded_excerpt(err, max_chars=limit),
                commit_sha=sha,
                remediation="Verify executable path, permissions, and runner.",
                summary=f"Runner raised {type(exc).__name__}: {err}",
                metadata=meta), strict_flag)
    cls = classify_test_failure(res.returncode,
                                res.stdout,
                                res.stderr,
                                timed_out=res.timed_out,
                                runner_kind=prep.runner_kind)
    status = _map_status(phase, cls)
    ok = status in (RedGreenStatus.RED_CONFIRMED,
                    RedGreenStatus.GREEN_CONFIRMED)
    raw_dur = float(res.duration_sec)
    safe_dur = raw_dur if math.isfinite(raw_dur) and raw_dur >= 0.0 else 0.0
    return _maybe_raise(
        RedGreenVerdict(phase=phase,
                        status=status,
                        passed=ok,
                        runner_kind=prep.runner_kind,
                        original_argv=prep.original_argv,
                        effective_argv=prep.effective_argv,
                        injected_flags=prep.injected_flags,
                        returncode=res.returncode,
                        timed_out=cls.timed_out,
                        duration_sec=safe_dur,
                        failure_kind=cls.kind,
                        matched_rule=cls.matched_rule,
                        evidence_lines=cls.evidence_lines,
                        stdout_excerpt=make_bounded_excerpt(res.stdout,
                                                            max_chars=limit),
                        stderr_excerpt=make_bounded_excerpt(res.stderr,
                                                            max_chars=limit),
                        commit_sha=sha,
                        remediation=_remediation_for(phase, status, cls),
                        summary=cls.summary,
                        metadata=meta), strict_flag)
