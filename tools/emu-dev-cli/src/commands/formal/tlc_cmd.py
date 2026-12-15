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
"""`emu-dev-cli formal check-tla`: TLC2 model checking command."""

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
    resolve_toolchain,
    validate_positive_float,
    validate_positive_int,
)
from commands.formal.receipt_writer import write_authoring_proof_receipt
from core.command import Command, CommandResult
from core.context import ExecutionContext
from core.errors import UsageError
from lib.formal.tlc_runner import (
    DEFAULT_MAX_HEAP_MB,
    DEFAULT_TLC_TIMEOUT_SEC,
    TlcDifferentialResult,
    TlcRunResult,
    TlcRunner,
)

TlcRunnerFactory = Callable[..., TlcRunner]


def _serialize_tlc_run(result: TlcRunResult) -> dict[str, Any]:
    return {
        "passed": result.passed,
        "returncode": result.returncode,
        "timed_out": result.timed_out,
        "duration_sec": round(result.duration_sec, 6),
        "states_generated": result.states_generated,
        "distinct_states": result.distinct_states,
        "depth": result.depth,
        "violated_kind":
            (result.violated_kind.value if result.violated_kind else None),
        "violated_name": result.violated_name,
        "matched_target": result.matched_target,
        "all_variables": list(result.all_variables),
        "coverage_entries": len(result.coverage),
        "dot_path": result.dot_path,
    }


def _serialize_tlc_diff(result: TlcDifferentialResult) -> dict[str, Any]:
    cov = result.coverage_check
    return {
        "passed": result.passed,
        "mode": "differential",
        "target": result.target,
        "buggy": _serialize_tlc_run(result.buggy),
        "fixed": _serialize_tlc_run(result.fixed),
        "companion_ran": cov.companion_ran,
        "impacted_count": cov.impacted_count,
        "fast_passed_disjuncts": list(cov.fast_passed_disjuncts),
        "companion_checked_disjuncts": list(cov.companion_checked_disjuncts),
        "deleted_disjunct_checks": list(cov.deleted_disjunct_checks),
        "quantifier_mode": cov.quantifier_mode.value,
        "env_parity_checked": result.env_parity is not None,
    }


def _render_tlc_table(mode: str, summary: dict[str, Any]) -> str:
    if mode == "differential":
        b = summary["buggy"]
        f = summary["fixed"]
        return "\n".join([
            "| Spec | Outcome | Distinct States | Depth | Violated / Target |",
            "| :--- | :--- | :--- | :--- | :--- |",
            f"| Buggy | rc={b['returncode']} | {b['distinct_states']} | "
            f"{b['depth']} | {b['matched_target'] or '-'} |",
            f"| Fixed | rc={f['returncode']} | {f['distinct_states']} | "
            f"{f['depth']} | - |",
        ])
    return "\n".join([
        "| Metric | Value |",
        "| :--- | :--- |",
        f"| Passed | {summary['passed']} |",
        f"| Distinct States | {summary['distinct_states']} |",
        f"| States Generated | {summary['states_generated']} |",
        f"| Depth | {summary['depth']} |",
    ])


class FormalCheckTlcCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Runs standalone or differential TLA+ TLC verification."""

    name = "check-tla"
    help_text = "Run TLA+ TLC2 standalone or differential model checking"
    description = (
        "Execute TLC2 in differential mode (--buggy-tla/--buggy-cfg with "
        "--fixed-tla/--fixed-cfg) or single-spec mode (--tla/--cfg). "
        "Optionally writes an authoring B1 receipt after TLC passes.")

    def __init__(
        self,
        *,
        resolver_factory: ResolverFactory | None = None,
        runner_factory: TlcRunnerFactory | None = None,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._resolver_factory = resolver_factory
        self._runner_factory = runner_factory
        self._provider_factory = provider_factory

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--mode",
            choices=("differential", "single"),
            default="differential",
            help="Check mode: 'differential' (Buggy vs Fixed) or 'single'",
        )
        for flag, help_text in (
            ("--tla", "Single-mode .tla path"),
            ("--cfg", "Single-mode .cfg path"),
            ("--buggy-tla", "Buggy .tla path"),
            ("--buggy-cfg", "Buggy .cfg path"),
            ("--fixed-tla", "Fixed .tla path"),
            ("--fixed-cfg", "Fixed .cfg path"),
            ("--target", "Expected invariant/property violated by buggy model"),
            ("--expect-violation",
             "Single-mode expected violated invariant or property name"),
            ("--dump-dot", "Write TLC state graph in DOT format to this path"),
            ("--java-bin", "Explicit java path"),
            ("--tla2tools-jar", "Explicit tla2tools.jar path"),
            ("--toolchain-cache-dir", "Override toolchain cache directory"),
        ):
            parser.add_argument(flag, default=None, help=help_text)
        for flag, help_text in (
            ("--expect-deadlock", "Expect checked/buggy model to deadlock"),
            ("--allow-deadlock", "Allow TLC -deadlock mode"),
            ("--no-require-target-in-cfg",
             "Skip checking that --target appears in buggy/fixed .cfg"),
            ("--no-enforce-env-parity",
             "Skip cross-spec shared environment parity check"),
            ("--allow-init-diff",
             "Permit Init operator differences in differential mode"),
            ("--no-enforce-non-vacuous",
             "Skip single-mode non-vacuous coverage assertion"),
            ("--download", "Download tla2tools.jar if missing from cache"),
        ):
            parser.add_argument(flag,
                                action="store_true",
                                default=False,
                                help=help_text)
        for flag, help_text in (
            ("--allowed-differing-op",
             "Operator allowed to differ between buggy and fixed specs"),
            ("--module-search-path",
             "Additional TLA+ module search directory (repeatable)"),
            ("--extra-tlc-arg",
             "Extra argument forwarded to single-mode TLC (repeatable)"),
        ):
            parser.add_argument(flag,
                                action="append",
                                default=[],
                                help=help_text)
        parser.add_argument(
            "--workers",
            default="1",
            help="TLC worker count or 'auto' (default: 1)",
        )
        parser.add_argument(
            "--timeout-sec",
            type=float,
            default=DEFAULT_TLC_TIMEOUT_SEC,
            help=("TLC execution timeout in seconds "
                  f"(default: {DEFAULT_TLC_TIMEOUT_SEC})"),
        )
        parser.add_argument(
            "--max-heap-mb",
            type=int,
            default=DEFAULT_MAX_HEAP_MB,
            help=f"JVM heap cap in MiB (default: {DEFAULT_MAX_HEAP_MB})",
        )
        add_receipt_write_flags(parser, include_proof_mode=False)

    def _resolve_runner(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> tuple[TlcRunner, str, str, float]:
        timeout = validate_positive_float(args.timeout_sec,
                                          label="--timeout-sec")
        heap = validate_positive_int(args.max_heap_mb, label="--max-heap-mb")
        if args.java_bin and args.tla2tools_jar:
            java_bin = os.fspath(args.java_bin)
            jar_path = os.fspath(args.tla2tools_jar)
        else:
            allow_dl = bool(args.download)
            resolver = resolve_toolchain(
                ctx,
                cache_dir=args.toolchain_cache_dir,
                allow_download=allow_dl,
                resolver_factory=self._resolver_factory,
            )
            java_res, jar_res = resolver.resolve_tlc_pair(
                explicit_java_bin=args.java_bin,
                explicit_jar=args.tla2tools_jar,
                allow_download=allow_dl,
            )
            java_bin, jar_path = java_res.path, jar_res.path
        factory = self._runner_factory or TlcRunner
        runner = factory(
            java_bin=java_bin,
            tla2tools_jar=jar_path,
            runner=ctx.process_runner,
            workers=args.workers,
            timeout_sec=timeout,
            max_heap_mb=heap,
        )
        return runner, java_bin, jar_path, timeout

    def execute(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> CommandResult[dict[str, Any]]:
        mode = str(args.mode)
        if args.write_receipt:
            if mode == "single":
                raise UsageError(
                    "--write-receipt is not permitted with --mode single.",
                    remediation=(
                        "Run `--mode differential` with full parity and target "
                        "checks to write a cached authoring proof receipt."),
                )
            weakening = [
                flag for flag, enabled in (
                    ("--no-enforce-env-parity", args.no_enforce_env_parity),
                    ("--no-require-target-in-cfg",
                     args.no_require_target_in_cfg),
                    ("--allow-init-diff", args.allow_init_diff),
                    ("--allowed-differing-op", args.allowed_differing_op),
                ) if enabled
            ]
            if weakening:
                raise UsageError(
                    "--write-receipt cannot be combined with "
                    f"{', '.join(weakening)}.",
                    remediation=(
                        "Keep environment parity, Init parity, and target "
                        "config checks enabled when writing an authoring "
                        "proof receipt."),
                )
        if mode == "single":
            if not args.tla or not args.cfg:
                raise UsageError(
                    "Single mode requires both --tla and --cfg.",
                    remediation="Pass `--tla <spec.tla> --cfg <spec.cfg>`.",
                )
            artifacts: tuple[str, ...] = (str(args.tla), str(args.cfg))
        else:
            missing = [
                flag for flag, val in (
                    ("--buggy-tla", args.buggy_tla),
                    ("--buggy-cfg", args.buggy_cfg),
                    ("--fixed-tla", args.fixed_tla),
                    ("--fixed-cfg", args.fixed_cfg),
                ) if not val
            ]
            if missing:
                raise UsageError(
                    f"Differential mode missing required flags: {', '.join(missing)}.",
                    remediation=(
                        "Provide --buggy-tla, --buggy-cfg, --fixed-tla, "
                        "and --fixed-cfg (or use --mode single)."),
                )
            artifacts = (
                str(args.buggy_tla),
                str(args.buggy_cfg),
                str(args.fixed_tla),
                str(args.fixed_cfg),
            )
        runner, java_bin, jar_path, timeout = self._resolve_runner(args, ctx)
        search_paths = tuple(args.module_search_path or ())
        if mode == "single":
            res = runner.run_single(
                args.tla,
                args.cfg,
                expect_violation=args.expect_violation,
                expect_deadlock=bool(args.expect_deadlock),
                allow_deadlock=bool(args.allow_deadlock),
                module_search_paths=search_paths,
                dump_dot_path=args.dump_dot,
                extra_tlc_args=tuple(args.extra_tlc_arg or ()),
                timeout_sec=timeout,
                workers=args.workers,
                enforce_non_vacuous=not bool(args.no_enforce_non_vacuous),
            )
            payload: dict[str, Any] = {
                "mode": "single",
                **_serialize_tlc_run(res),
                "java_bin": java_bin,
                "tla2tools_jar": jar_path,
            }
            passed = bool(res.passed)
            summary = (
                f"TLC single check passed ({res.distinct_states} distinct states)"
                if passed else f"TLC single check failed (rc={res.returncode}, "
                f"timed_out={res.timed_out})")
        else:
            diff_res = runner.run_differential(
                buggy_tla=args.buggy_tla,
                buggy_cfg=args.buggy_cfg,
                fixed_tla=args.fixed_tla,
                fixed_cfg=args.fixed_cfg,
                target=args.target,
                expect_deadlock=bool(args.expect_deadlock),
                allow_deadlock=bool(args.allow_deadlock),
                require_target_in_cfg=not bool(args.no_require_target_in_cfg),
                module_search_paths=search_paths,
                dump_dot_path=args.dump_dot,
                timeout_sec=timeout,
                workers=args.workers,
                enforce_env_parity=not bool(args.no_enforce_env_parity),
                allow_init_diff=bool(args.allow_init_diff),
                allowed_differing_ops=tuple(args.allowed_differing_op or ()),
            )
            payload = {
                **_serialize_tlc_diff(diff_res),
                "java_bin": java_bin,
                "tla2tools_jar": jar_path,
            }
            passed = bool(diff_res.passed)
            summary = (
                f"TLC differential check passed (target={diff_res.target or 'auto'}, "
                f"fixed_distinct={diff_res.fixed.distinct_states})"
                if passed else
                f"TLC differential check failed (target={diff_res.target or 'auto'})"
            )
        if not passed:
            return CommandResult.failure(
                summary,
                data=payload,
                action="formal check-tla",
                markdown_table=_render_tlc_table(mode, payload),
            )
        if args.write_receipt:
            opts = receipt_options_from_args(args, default_artifacts=artifacts)
            payload["receipt"] = write_authoring_proof_receipt(
                ctx,
                engine="tlc",
                options=opts,
                metadata={
                    "mode": mode,
                    "target": args.target
                },
                provider_factory=self._provider_factory,
            )
        return CommandResult.success(
            payload,
            action="formal check-tla",
            summary=summary,
            markdown_table=_render_tlc_table(mode, payload),
        )
