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
"""`emu-dev-cli formal verify-red-green`: anti-flake RED/GREEN verifier."""

from __future__ import annotations

import argparse
from typing import Any

from commands.formal.common import (
    validate_positive_float,
    validate_positive_int,
)
from commands.formal.receipt_writer import write_verdict_json_file
from core.command import Command, CommandResult
from core.context import ExecutionContext
from core.errors import UsageError
from lib.formal.red_green import (
    DEFAULT_EXCERPT_MAX_CHARS,
    DEFAULT_RED_GREEN_TIMEOUT_SEC,
    RedGreenPairVerdict,
    RedGreenVerdict,
    RedGreenVerifier,
    RunnerKind,
)

_RUNNER_KIND_CHOICES: tuple[str, ...] = tuple(k.value for k in RunnerKind)


def _parse_kv_pairs(raw_items: list[str], *, flag_name: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in raw_items:
        if "=" not in entry:
            raise UsageError(
                f"Invalid {flag_name} entry {entry!r}; expected KEY=VALUE.",
                remediation=f"Format each {flag_name} item as `KEY=VALUE`.",
            )
        key, value = entry.split("=", 1)
        if not key:
            raise UsageError(
                f"Empty key in {flag_name} entry {entry!r}.",
                remediation=
                f"Provide a non-empty key before '=' for {flag_name}.",
            )
        out[key] = value
    return out


def _render_verdict_table(
        verdict: RedGreenVerdict | RedGreenPairVerdict) -> str:
    if isinstance(verdict, RedGreenPairVerdict):
        r = verdict.red
        g = verdict.green
        rows = [
            "| Phase | Status | Passed | Return Code | Runner |",
            "| :--- | :--- | :--- | :--- | :--- |",
            f"| RED | {r.status.value} | {r.passed} | {r.returncode} | "
            f"{r.runner_kind.value} |",
        ]
        if g is not None:
            rows.append(
                f"| GREEN | {g.status.value} | {g.passed} | {g.returncode} | "
                f"{g.runner_kind.value} |")
        else:
            rows.append("| GREEN | skipped | false | - | - |")
        return "\n".join(rows)
    return "\n".join([
        "| Phase | Status | Passed | Return Code | Runner |",
        "| :--- | :--- | :--- | :--- | :--- |",
        f"| {verdict.phase.value.upper()} | {verdict.status.value} | "
        f"{verdict.passed} | {verdict.returncode} | "
        f"{verdict.runner_kind.value} |",
    ])


class FormalVerifyRedGreenCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Runs deterministic anti-flake RED/GREEN verification checks."""

    name = "verify-red-green"
    help_text = "Run anti-flake RED/GREEN test verification and emit verdict JSON"
    description = (
        "Execute a RED (expected assertion failure), GREEN (expected pass), "
        "or paired RED->GREEN test invocation via RedGreenVerifier. Injects "
        "--nocache_test_results for Bazel and rejects flake-masking flags such "
        "as --flaky_test_attempts and --runs_per_test_detects_flakes.")

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--mode",
            choices=("red", "green", "pair"),
            default="red",
            help="Verification phase: 'red', 'green', or 'pair' (default: red)",
        )
        parser.add_argument(
            "--red-cmd",
            action="append",
            default=[],
            help=(
                "One argv token of the RED test command (repeatable, preserves "
                "leading '-' flags cleanly)"),
        )
        parser.add_argument(
            "--green-cmd",
            action="append",
            default=[],
            help=("One argv token of the GREEN test command (repeatable, "
                  "defaults to --red-cmd in pair mode)"),
        )
        parser.add_argument(
            "--cwd",
            default=None,
            help="Working directory for test command execution",
        )
        parser.add_argument(
            "--green-cwd",
            default=None,
            help="Optional separate working directory for the GREEN step",
        )
        parser.add_argument(
            "--runner-kind",
            choices=_RUNNER_KIND_CHOICES,
            default=None,
            help="Explicit test runner kind override (auto-detected if omitted)",
        )
        parser.add_argument(
            "--no-inject-nocache",
            action="store_true",
            default=False,
            help="Disable automatic --nocache_test_results injection for Bazel",
        )
        parser.add_argument(
            "--allow-stress-runs-per-test",
            action="store_true",
            default=False,
            help="Permit --runs_per_test=N during GREEN stress checks",
        )
        parser.add_argument(
            "--run-green-on-red-failure",
            action="store_true",
            default=False,
            help="In pair mode, still execute GREEN even if RED did not confirm",
        )
        parser.add_argument(
            "--timeout-sec",
            type=float,
            default=DEFAULT_RED_GREEN_TIMEOUT_SEC,
            help=("Per-command execution timeout in seconds "
                  f"(default: {DEFAULT_RED_GREEN_TIMEOUT_SEC})"),
        )
        parser.add_argument(
            "--max-excerpt-chars",
            type=int,
            default=DEFAULT_EXCERPT_MAX_CHARS,
            help=("Maximum stdout/stderr excerpt length "
                  f"(default: {DEFAULT_EXCERPT_MAX_CHARS})"),
        )
        parser.add_argument(
            "--red-commit-sha",
            default=None,
            help="Optional 40/64-hex Git SHA associated with the RED run",
        )
        parser.add_argument(
            "--green-commit-sha",
            default=None,
            help="Optional 40/64-hex Git SHA associated with the GREEN run",
        )
        parser.add_argument(
            "--env",
            action="append",
            default=[],
            help="Extra environment variable KEY=VALUE (repeatable)",
        )
        parser.add_argument(
            "--meta",
            action="append",
            default=[],
            help="Metadata annotation KEY=VALUE stored on verdict (repeatable)",
        )
        parser.add_argument(
            "--receipt-out",
            default=None,
            help="Optional path to write canonical RedGreen verdict JSON",
        )
        parser.add_argument(
            "--fsync",
            action="store_true",
            default=False,
            help="Call fsync when writing --receipt-out JSON file",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            default=False,
            help="Raise FormalGateError when RED/GREEN verification fails",
        )

    def execute(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> CommandResult[dict[str, Any]]:
        mode = str(args.mode)
        timeout = validate_positive_float(args.timeout_sec,
                                          label="--timeout-sec")
        max_chars = validate_positive_int(args.max_excerpt_chars,
                                          label="--max-excerpt-chars")
        extra_env = (_parse_kv_pairs(list(args.env), flag_name="--env")
                     if args.env else None)
        metadata = (_parse_kv_pairs(list(args.meta), flag_name="--meta")
                    if args.meta else None)
        runner_kind = RunnerKind(args.runner_kind) if args.runner_kind else None
        inject_nocache = not bool(args.no_inject_nocache)
        red_argv = list(args.red_cmd or ())
        green_argv = list(args.green_cmd or ())
        verifier = RedGreenVerifier(
            ctx.process_runner,
            timeout_sec=timeout,
            max_excerpt_chars=max_chars,
            cwd=args.cwd,
            env=extra_env,
            inject_nocache=inject_nocache,
        )
        verdict: RedGreenVerdict | RedGreenPairVerdict
        if mode == "red":
            if not red_argv:
                raise UsageError(
                    "RED mode requires at least one --red-cmd token.",
                    remediation="Pass repeated `--red-cmd=<token>` arguments.",
                )
            verdict = verifier.verify_red(
                red_argv,
                runner_kind=runner_kind,
                commit_sha=args.red_commit_sha,
                metadata=metadata,
                strict=bool(args.strict),
            )
            summary = f"RED check {verdict.status.value}: {verdict.summary}"
        elif mode == "green":
            if not green_argv:
                raise UsageError(
                    "GREEN mode requires at least one --green-cmd token.",
                    remediation="Pass repeated `--green-cmd=<token>` arguments.",
                )
            verdict = verifier.verify_green(
                green_argv,
                cwd=args.green_cwd or args.cwd,
                runner_kind=runner_kind,
                allow_stress_runs_per_test=bool(
                    args.allow_stress_runs_per_test),
                commit_sha=args.green_commit_sha,
                metadata=metadata,
                strict=bool(args.strict),
            )
            summary = f"GREEN check {verdict.status.value}: {verdict.summary}"
        else:
            if not red_argv:
                raise UsageError(
                    "Pair mode requires at least one --red-cmd token.",
                    remediation="Pass repeated `--red-cmd=<token>` arguments.",
                )
            verdict = verifier.verify_pair(
                red_argv,
                green_argv if green_argv else None,
                red_cwd=args.cwd,
                green_cwd=args.green_cwd or args.cwd,
                runner_kind=runner_kind,
                allow_stress_runs_per_test=bool(
                    args.allow_stress_runs_per_test),
                red_commit_sha=args.red_commit_sha,
                green_commit_sha=args.green_commit_sha,
                run_green_on_red_failure=bool(args.run_green_on_red_failure),
                metadata=metadata,
                strict=bool(args.strict),
            )
            g_status = (verdict.green.status.value
                        if verdict.green is not None else "skipped")
            summary = (f"RED/GREEN pair: red={verdict.red.status.value}, "
                       f"green={g_status}")
        payload: dict[str, Any] = {
            "mode": mode,
            "passed": verdict.passed,
            "verdict": verdict.to_dict(),
            "summary_verdict": verdict.to_summary_dict(),
        }
        if args.receipt_out:
            saved = write_verdict_json_file(
                args.receipt_out,
                verdict.to_json(indent=2),
                fsync=bool(args.fsync),
                label="red-green verdict receipt",
            )
            payload["receipt_path"] = str(saved)
        table = _render_verdict_table(verdict)
        if not verdict.passed:
            return CommandResult.failure(
                summary,
                data=payload,
                action="formal verify-red-green",
                markdown_table=table,
            )
        return CommandResult.success(
            payload,
            action="formal verify-red-green",
            summary=summary,
            markdown_table=table,
        )
