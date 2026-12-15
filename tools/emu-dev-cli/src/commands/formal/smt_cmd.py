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
"""`emu-dev-cli formal verify-smt`: Z3 / SMT-LIB2 solver command."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import os
from typing import Any

from commands.formal.anchor_parse import (
    add_receipt_write_flags,
    receipt_options_from_args,
)
from commands.formal.common import (
    ProviderFactory,
    ResolverFactory,
    read_bounded_text_file,
    resolve_toolchain,
    validate_optional_positive_int,
    validate_positive_float,
    validate_positive_int,
)
from commands.formal.receipt_writer import write_authoring_proof_receipt
from core.command import Command, CommandResult
from core.context import ExecutionContext
from core.errors import FormalGateError, UsageError
from lib.formal.smt_runner import (
    DEFAULT_SMT_TIMEOUT_SEC,
    STATUS_VERIFIED,
    SmtDifferentialRunVerdict,
    SmtEquivalenceRunVerdict,
    SmtQueryOutcome,
    SmtRunner,
)
from lib.formal.smt_types import SmtDifferentialPair

SmtRunnerFactory = Callable[..., SmtRunner]


def _serialize_outcome(
        outcome: SmtQueryOutcome | None) -> dict[str, Any] | None:
    if outcome is None:
        return None
    return {
        "label": outcome.label,
        "backend": outcome.backend,
        "verdicts": list(outcome.verdicts),
        "returncode": outcome.returncode,
        "timed_out": outcome.timed_out,
        "duration_sec": round(outcome.duration_sec, 6),
        "error_codes": list(outcome.error_codes),
    }


def _serialize_diff_verdict(
        verdict: SmtDifferentialRunVerdict) -> dict[str, Any]:
    return {
        "mode": "differential",
        "status": verdict.status,
        "passed": verdict.passed,
        "backend": verdict.backend,
        "reason": verdict.reason,
        "is_constant_state_reset": verdict.is_constant_state_reset,
        "has_domain_restriction": verdict.has_domain_restriction,
        "environment_digest_sha256": verdict.environment_digest.sha256,
        "buggy": _serialize_outcome(verdict.buggy_outcome),
        "fixed": _serialize_outcome(verdict.fixed_outcome),
        "progress": _serialize_outcome(verdict.progress_outcome),
        "sensitivity_count": len(verdict.sensitivity_outcomes),
        "cardinality_count": len(verdict.cardinality_outcomes),
    }


def _serialize_equiv_verdict(
        verdict: SmtEquivalenceRunVerdict) -> dict[str, Any]:
    return {
        "mode": "equivalence",
        "status": verdict.status,
        "passed": verdict.passed,
        "backend": verdict.backend,
        "reason": verdict.reason,
        "has_domain_restriction": verdict.has_domain_restriction,
        "main": _serialize_outcome(verdict.main_outcome),
        "progress": _serialize_outcome(verdict.progress_outcome),
        "sensitivity_count": len(verdict.sensitivity_outcomes),
        "cardinality_count": len(verdict.cardinality_outcomes),
    }


class FormalVerifySmtCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Executes differential, equivalence, or raw SMT-LIB2 checks via Z3."""

    name = "verify-smt"
    help_text = "Run Z3 / SMT-LIB2 differential, equivalence, or query proof checks"
    description = (
        "Validate and execute SMT-LIB2 proofs through SmtRunner (z3 CLI or "
        "libz3). Optionally writes an authoring B1 receipt after verification.")

    def __init__(
        self,
        *,
        resolver_factory: ResolverFactory | None = None,
        runner_factory: SmtRunnerFactory | None = None,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._resolver_factory = resolver_factory
        self._runner_factory = runner_factory
        self._provider_factory = provider_factory

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--mode",
            choices=("differential", "equivalence", "query"),
            default="differential",
            help="SMT mode: 'differential', 'equivalence', or raw 'query'",
        )
        parser.add_argument("--buggy-smt",
                            default=None,
                            help="Buggy .smt2 file")
        parser.add_argument("--fixed-smt",
                            default=None,
                            help="Fixed .smt2 file")
        parser.add_argument("--smt",
                            default=None,
                            help="Equivalence or query .smt2 file")
        parser.add_argument("--step-fn",
                            default="step",
                            help="Step define-fun name (differential)")
        parser.add_argument(
            "--post-state-var",
            default="post",
            help="Post-state const name (differential)",
        )
        parser.add_argument("--old-step-fn",
                            default="old_step",
                            help="Old step name (equivalence)")
        parser.add_argument("--new-step-fn",
                            default="new_step",
                            help="New step name (equivalence)")
        parser.add_argument(
            "--old-post-var",
            default=None,
            help="Old post-state variable name (equivalence)",
        )
        parser.add_argument(
            "--new-post-var",
            default=None,
            help="New post-state variable name (equivalence)",
        )
        parser.add_argument(
            "--success-ctor",
            default=None,
            help="Expected algebraic datatype success constructor name",
        )
        parser.add_argument(
            "--allow-constant-state-reset",
            action="store_true",
            default=False,
            help="Permit constant-state-reset differential SMT proofs",
        )
        parser.add_argument(
            "--expected-count",
            type=int,
            default=1,
            help="Expected (check-sat) verdict count for --mode query",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            default=False,
            help=("Raise FormalGateError on counterexample or inconclusive "
                  "verdict instead of returning structured failure"),
        )
        parser.add_argument(
            "--timeout-sec",
            type=float,
            default=DEFAULT_SMT_TIMEOUT_SEC,
            help=
            f"Per-query timeout in seconds (default: {DEFAULT_SMT_TIMEOUT_SEC})",
        )
        parser.add_argument(
            "--memory-max-mb",
            type=int,
            default=None,
            help="Maximum Z3 solver memory cap in MiB",
        )
        parser.add_argument(
            "--rlimit",
            type=int,
            default=None,
            help="Maximum Z3 solver resource limit (rlimit)",
        )
        parser.add_argument("--z3-bin", default=None, help="Explicit z3 path")
        parser.add_argument("--libz3-path", default=None, help="Explicit libz3")
        parser.add_argument(
            "--prefer-libz3",
            action="store_true",
            default=False,
            help="Prefer libz3 shared library over z3 CLI when both are present",
        )
        parser.add_argument(
            "--toolchain-cache-dir",
            default=None,
            help="Override local toolchain cache directory",
        )
        add_receipt_write_flags(parser, include_proof_mode=False)

    def _build_runner(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> tuple[SmtRunner, float]:
        timeout = validate_positive_float(args.timeout_sec,
                                          label="--timeout-sec")
        mem = validate_optional_positive_int(args.memory_max_mb,
                                             label="--memory-max-mb")
        rlim = validate_optional_positive_int(args.rlimit, label="--rlimit")
        z3_bin: str | None = (os.fspath(args.z3_bin) if args.z3_bin else None)
        libz3: str | None = (os.fspath(args.libz3_path)
                             if args.libz3_path else None)
        if z3_bin is None and libz3 is None:
            resolver = resolve_toolchain(
                ctx,
                cache_dir=args.toolchain_cache_dir,
                allow_download=False,
                resolver_factory=self._resolver_factory,
            )
            z3_res = resolver.resolve_z3(required=False, probe_version=False)
            if not z3_res.available:
                raise FormalGateError(
                    "No local Z3 binary or libz3 shared library detected.",
                    error_code="Z3_UNAVAILABLE",
                    remediation=
                    (z3_res.fallback_hint or
                     "Install z3, pass --z3-bin/--libz3-path, or verify in Lean 4."
                    ),
                )
            z3_bin = z3_res.z3_bin
            libz3 = z3_res.libz3_path
        factory = self._runner_factory or SmtRunner
        runner = factory(
            process_runner=ctx.process_runner,
            z3_bin=z3_bin,
            libz3_path=libz3,
            prefer_libz3=bool(args.prefer_libz3),
            default_timeout_sec=timeout,
            memory_max_mb=mem,
            rlimit=rlim,
        )
        return runner, timeout

    def execute(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> CommandResult[dict[str, Any]]:
        mode = str(args.mode)
        if args.write_receipt and mode == "query":
            raise UsageError(
                "--write-receipt is not permitted with --mode query.",
                remediation=(
                    "Run `--mode differential` or `--mode equivalence` to "
                    "write an authoring proof receipt."),
            )
        strict = bool(args.strict)
        if mode == "differential":
            if not args.buggy_smt or not args.fixed_smt:
                raise UsageError(
                    "Differential mode requires --buggy-smt and --fixed-smt.",
                    remediation=
                    "Supply both SMT-LIB2 scripts for differential verification.",
                )
            b_path, b_src = read_bounded_text_file(args.buggy_smt,
                                                   label="buggy smt")
            f_path, f_src = read_bounded_text_file(args.fixed_smt,
                                                   label="fixed smt")
            runner, timeout = self._build_runner(args, ctx)
            pair = SmtDifferentialPair(
                buggy_source=b_src,
                fixed_source=f_src,
                step_fn=args.step_fn,
                post_state_var=args.post_state_var,
                success_ctor=args.success_ctor,
                allow_constant_state_reset=bool(
                    args.allow_constant_state_reset),
                buggy_label=b_path.name,
                fixed_label=f_path.name,
            )
            verdict = runner.run_differential_pair(pair,
                                                   timeout_sec=timeout,
                                                   strict=strict)
            payload = _serialize_diff_verdict(verdict)
            artifacts: tuple[str, ...] = (str(b_path), str(f_path))
            is_reset = verdict.is_constant_state_reset
            has_restr = verdict.has_domain_restriction
            passed = verdict.passed and verdict.status == STATUS_VERIFIED
            summary = f"SMT differential status={verdict.status} ({verdict.backend})"
        elif mode == "equivalence":
            if not args.smt:
                raise UsageError(
                    "Equivalence mode requires --smt.",
                    remediation="Pass `--smt <equiv.smt2>`.",
                )
            s_path, src = read_bounded_text_file(args.smt, label="equiv smt")
            runner, timeout = self._build_runner(args, ctx)
            eq_verdict = runner.run_equivalence_proof(
                src,
                old_step_fn=args.old_step_fn,
                new_step_fn=args.new_step_fn,
                old_post_var=args.old_post_var,
                new_post_var=args.new_post_var,
                success_ctor=args.success_ctor,
                timeout_sec=timeout,
                label=s_path.name,
                strict=strict,
            )
            payload = _serialize_equiv_verdict(eq_verdict)
            artifacts = (str(s_path),)
            is_reset = False
            has_restr = eq_verdict.has_domain_restriction
            passed = eq_verdict.passed and eq_verdict.status == STATUS_VERIFIED
            summary = (
                f"SMT equivalence status={eq_verdict.status} ({eq_verdict.backend})"
            )
        else:
            if not args.smt:
                raise UsageError(
                    "Query mode requires --smt.",
                    remediation="Pass `--smt <query.smt2>`.",
                )
            exp_cnt = validate_positive_int(args.expected_count,
                                            label="--expected-count")
            q_path, src = read_bounded_text_file(args.smt, label="query smt")
            runner, timeout = self._build_runner(args, ctx)
            outcome = runner.evaluate_query(
                src,
                expected_count=exp_cnt,
                timeout_sec=timeout,
                label=q_path.name,
            )
            passed = not outcome.timed_out and outcome.returncode == 0
            status_str = ("completed" if passed else
                          ("timeout" if outcome.timed_out else "failed"))
            payload = {
                "mode": "query",
                "passed": passed,
                "status": status_str,
                "outcome": _serialize_outcome(outcome),
            }
            artifacts = (str(q_path),)
            is_reset = False
            has_restr = False
            summary = f"SMT query verdicts={list(outcome.verdicts)}"
        if not passed:
            return CommandResult.failure(summary,
                                         data=payload,
                                         action="formal verify-smt")
        if args.write_receipt:
            default_mode = ("equivalence_proof" if mode == "equivalence" else
                            "state_transition_proof")
            opts = receipt_options_from_args(
                args,
                proof_mode=default_mode,
                is_constant_state_reset=is_reset,
                has_domain_restriction=has_restr,
                default_artifacts=artifacts,
            )
            payload["receipt"] = write_authoring_proof_receipt(
                ctx,
                engine="smt",
                options=opts,
                metadata={
                    "mode": mode,
                    "status": payload["status"]
                },
                provider_factory=self._provider_factory,
            )
        return CommandResult.success(payload,
                                     action="formal verify-smt",
                                     summary=summary)
