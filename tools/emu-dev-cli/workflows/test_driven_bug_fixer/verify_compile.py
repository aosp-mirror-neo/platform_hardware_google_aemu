#!/usr/bin/env python3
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
"""Verifier for compilation and RED/GREEN tests in test-driven-bug-fixer.

Verifies compilation first and, when a test command is configured (via
`--test-cmd` or `{cache-dir}/test_target_{state_id}.txt`), executes the RED
(`--phase test`) or GREEN (`--phase fix`) check via `lib.formal.red_green`.
Direct CLI execution requires `PYTHONPATH=tools/emu-dev-cli/src`
(automatically supplied when invoked by `yaml_runner.py`).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from core.errors import (
    FormalGateError,
    redact_command_args,
    redact_sensitive_text,
)
from core.process import ProcessRunner, SubprocessRunner
from lib.formal.red_green import (
    DEFAULT_RED_GREEN_TIMEOUT_SEC,
    verify_green_step,
    verify_red_step,
)

try:
    from workflows.test_driven_bug_fixer.verdict_io import (
        LEGACY_TARGET_TOKENS,
        LEGACY_TEST_CMD_TOKENS,
        LEGACY_VERDICT_TOKENS,
        MAX_TEST_TARGET_BYTES,
        check_prior_verdict,
        clear_stale_verdict,
        format_verdict_summary,
        load_prior_red_verdict,
        norm_legacy,
        parse_test_command,
        read_test_target_file,
        split_cmd_tokens,
        write_verdict_file as _write_verdict_file,
    )
except ImportError:
    from verdict_io import (  # type: ignore[import-not-found,no-redef]
        LEGACY_TARGET_TOKENS,
        LEGACY_TEST_CMD_TOKENS,
        LEGACY_VERDICT_TOKENS,
        MAX_TEST_TARGET_BYTES,
        check_prior_verdict,
        clear_stale_verdict,
        format_verdict_summary,
        load_prior_red_verdict,
        norm_legacy,
        parse_test_command,
        read_test_target_file,
        split_cmd_tokens,
        write_verdict_file as _write_verdict_file,
    )

__all__ = [
    "MAX_TEST_TARGET_BYTES",
    "format_verdict_summary",
    "main",
    "parse_test_command",
    "read_test_target_file",
    "verify_compile",
]


def _build_shell_cmd(cmd: str) -> list[str]:
    """Builds the argv list used to run `cmd` across POSIX and Windows."""
    if os.name != "nt" or os.path.exists("/bin/bash"):
        return ["/bin/bash", "-c", cmd]
    if not any(op in cmd for op in ("&&", "||", "|", ">", "<")):
        tokens = split_cmd_tokens(cmd)
        if tokens and tokens[0] in ("python3", "python"):
            tokens[0] = sys.executable
        return tokens
    return ["cmd.exe", "/d", "/s", "/c", cmd]


def _resolve_test_command(
    test_cmd: str,
    test_target_file: str | os.PathLike[str] | None,
    phase: str,
    prior_verdict: str | None,
) -> tuple[tuple[str, ...] | None, str | None, str | None]:
    """Resolves argv with `--test-cmd` taking precedence over `test_target_file`.

    On `phase == "fix"`, when reading from `test_target_file` and a
    `prior_verdict` file exists, parses it strictly via
    `RedGreenVerdict.from_json` and verifies `redact_command_args(argv)`
    matches the recorded RED verdict `original_argv`. When neither test source
    is set on `phase == "fix"`, fails closed if `prior_verdict` exists as a
    regular file on disk so deleting the target file between RED and GREEN
    cannot silently skip test verification.
    """
    norm_cmd = norm_legacy(test_cmd, LEGACY_TEST_CMD_TOKENS) or ""
    if norm_cmd.strip():
        argv, err = parse_test_command(norm_cmd, source="--test-cmd")
        return argv, "cli", err
    norm_target = norm_legacy(test_target_file, LEGACY_TARGET_TOKENS)
    if norm_target and norm_target.strip():
        raw, read_err = read_test_target_file(norm_target)
        if read_err is not None:
            return None, None, read_err
        if raw is not None:
            argv, err = parse_test_command(
                raw, source=f"test target file '{norm_target}'"
            )
            if err is not None or argv is None:
                return None, None, err
            if phase == "fix":
                prior, prior_err = load_prior_red_verdict(prior_verdict)
                if prior_err is not None:
                    return None, None, prior_err
                if prior is not None:
                    redacted_argv = redact_command_args(argv)
                    if redacted_argv != prior.original_argv:
                        return (
                            None,
                            None,
                            f"Error: Test target file '{norm_target}' command "
                            f"{list(redacted_argv)!r} does not match prior "
                            f"RED verdict '{prior_verdict}' command "
                            f"{list(prior.original_argv)!r}; cannot bypass "
                            "RED/GREEN gate. Next step: restore the recorded "
                            "test command or re-run Step 1 RED verification.",
                        )
            return argv, "file", None
    if phase == "fix":
        has_prior, prior_err = check_prior_verdict(prior_verdict)
        if prior_err is not None:
            return None, None, prior_err
        if has_prior:
            label = norm_target or "<unset>"
            return (
                None,
                None,
                f"Error: Missing test target file '{label}' after prior RED "
                f"verdict '{prior_verdict}'; cannot bypass GREEN check.",
            )
    return None, None, None


def _fail(msg: str, verdict_out: str | None, rc: int = 1) -> int:
    clear_stale_verdict(verdict_out)
    print(msg, file=sys.stderr)
    return rc


def _run_red_green_check(
    phase: str,
    argv: tuple[str, ...],
    work_dir: Path,
    source_label: str,
    timeout_sec: float,
    verdict_out: str | None,
    runner: ProcessRunner,
) -> int:
    """Executes `verify_red_step`/`verify_green_step` and reports verdict."""
    if phase not in ("test", "fix"):
        return _fail(
            f"Error: Unsupported --phase {phase!r}; expected 'test' or 'fix'.",
            verdict_out,
        )
    step_fn = verify_red_step if phase == "test" else verify_green_step
    try:
        verdict = step_fn(
            argv,
            runner=runner,
            cwd=str(work_dir),
            timeout_sec=timeout_sec,
            inject_nocache=True,
            metadata={"phase": phase, "source": source_label},
        )
    except FormalGateError as exc:
        rem = f" {exc.remediation}" if exc.remediation else ""
        return _fail(
            f"Error: {redact_sensitive_text(f'{exc}{rem}')}", verdict_out
        )
    if verdict_out is not None and verdict_out.strip():
        if err := _write_verdict_file(verdict_out, verdict):
            clear_stale_verdict(verdict_out)
            print(err, file=sys.stderr)
            return 1
    summary = format_verdict_summary(verdict)
    print(summary, file=sys.stdout if verdict.passed else sys.stderr)
    return 0 if verdict.passed else 1


def verify_compile(
    cmd: str,
    cwd: str | None = None,
    timeout: int | float | None = 600,
    phase: str = "",
    *,
    runner: ProcessRunner | None = None,
    test_cmd: str = "",
    test_target_file: str | os.PathLike[str] | None = None,
    test_timeout: int | float | None = None,
    verdict_out: str | os.PathLike[str] | None = None,
    prior_verdict: str | os.PathLike[str] | None = None,
) -> int:
    """Runs compile verification and optional RED/GREEN test checking.

    Precedence: non-empty `test_cmd` overrides `test_target_file`. Unexpanded
    legacy placeholders (`{test-cmd}`, `{test-target-file}`,
    `{red-verdict-file}`, `{green-verdict-file}`) normalize to compile-only
    fallback for pre-upgrade `STATE-*.yaml` sessions. On `phase == "fix"`, when
    `test_target_file` is read and `prior_verdict` exists, parses it strictly
    as a passing RED verdict and requires matching redacted argv; when no test
    command is present and `prior_verdict` exists as a regular file, fails
    closed instead of silently skipping GREEN. Both failure exits and
    compile-only fallback unlink any pre-existing regular `verdict_out` file
    to avoid leaving stale verdict JSON on disk.
    """
    norm_out = norm_legacy(verdict_out, LEGACY_VERDICT_TOKENS)
    norm_prior = norm_legacy(prior_verdict, LEGACY_VERDICT_TOKENS)
    if not cmd or not cmd.strip():
        return _fail("Error: No compilation command specified.", norm_out)
    work_dir = Path(cwd).resolve() if cwd and str(cwd).strip() else Path.cwd()
    if not work_dir.is_dir():
        return _fail(
            f"Error: Working directory '{work_dir}' does not exist.", norm_out
        )
    phase_str = f" [{phase}]" if phase else ""
    active_runner = runner if runner is not None else SubprocessRunner()
    timeout_val = float(timeout) if timeout is not None else None
    try:
        proc = active_runner.run(
            _build_shell_cmd(cmd),
            cwd=str(work_dir),
            timeout_sec=timeout_val,
            check=False,
            kill_process_group=True,
        )
    except Exception as exc:
        safe_err = redact_sensitive_text(str(exc))
        return _fail(
            f"Compilation{phase_str} failed to execute: {safe_err}", norm_out
        )
    if proc.timed_out:
        partial = redact_sensitive_text(
            proc.stderr.strip() or proc.stdout.strip()
        )
        tail = f"\nPartial output:\n{partial}" if partial else ""
        return _fail(
            f"Compilation{phase_str} timed out after {timeout} seconds "
            f"while running '{redact_sensitive_text(cmd)}' in '{work_dir}'. "
            f"Next step: Increase --timeout or inspect hung build processes."
            f"{tail}",
            norm_out,
        )
    if proc.returncode != 0:
        raw_out = (
            proc.stderr.strip()
            or proc.stdout.strip()
            or f"Exited with code {proc.returncode}"
        )
        return _fail(
            f"Compilation{phase_str} failed with exit code {proc.returncode}:\n"
            f"{redact_sensitive_text(raw_out)}",
            norm_out,
            rc=proc.returncode,
        )
    print(f"Compilation{phase_str} succeeded.")
    test_argv, source_label, res_err = _resolve_test_command(
        test_cmd, test_target_file, phase, norm_prior
    )
    if res_err is not None:
        return _fail(res_err, norm_out)
    if test_argv is None or source_label is None:
        clear_stale_verdict(norm_out)
        return 0
    eff_timeout = (
        float(test_timeout)
        if test_timeout is not None
        else (
            timeout_val
            if timeout_val is not None
            else DEFAULT_RED_GREEN_TIMEOUT_SEC
        )
    )
    return _run_red_green_check(
        phase,
        test_argv,
        work_dir,
        source_label,
        eff_timeout,
        norm_out,
        active_runner,
    )


def main(
    argv: list[str] | None = None, *, runner: ProcessRunner | None = None
) -> int:
    parser = argparse.ArgumentParser(
        description="Verify compile and RED/GREEN steps."
    )
    parser.add_argument("--cmd", required=True, help="Build command.")
    parser.add_argument("--cwd", default=None, help="Working directory.")
    parser.add_argument(
        "--timeout", type=int, default=600, help="Build timeout (s)."
    )
    parser.add_argument(
        "--phase", default="", help="Phase ('test'=RED, 'fix'=GREEN)."
    )
    parser.add_argument(
        "--test-cmd", default="", help="Optional single-line test cmd."
    )
    parser.add_argument(
        "--test-target-file", default=None, help="Saved test cmd file."
    )
    parser.add_argument(
        "--test-timeout", type=float, default=None, help="Test timeout (s)."
    )
    parser.add_argument(
        "--verdict-out", default=None, help="RedGreenVerdict JSON path."
    )
    parser.add_argument(
        "--prior-verdict", default=None, help="Prior RED verdict JSON path."
    )
    args = parser.parse_args(argv)
    return verify_compile(
        cmd=args.cmd,
        cwd=args.cwd,
        timeout=args.timeout,
        phase=args.phase,
        runner=runner,
        test_cmd=args.test_cmd,
        test_target_file=args.test_target_file,
        test_timeout=args.test_timeout,
        verdict_out=args.verdict_out,
        prior_verdict=args.prior_verdict,
    )


if __name__ == "__main__":
    sys.exit(main())
