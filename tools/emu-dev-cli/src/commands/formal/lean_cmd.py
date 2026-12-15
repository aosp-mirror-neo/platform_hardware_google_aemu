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
"""`emu-dev-cli formal verify-lean`: Lean 4 preflight & compilation command."""

from __future__ import annotations

import argparse
import os
from typing import Any

from commands.formal.anchor_parse import (
    add_receipt_write_flags,
    receipt_options_from_args,
)
from commands.formal.common import (
    ProviderFactory,
    ResolverFactory,
    parse_strict_json_file,
    read_bounded_text_file,
    resolve_toolchain,
    validate_positive_float,
    validate_positive_int,
)
from commands.formal.lean_specs import (
    LeanProofRequest,
    LeanRunnerFactory,
    make_lean_runner,
    parse_witness_bundle,
    run_syntax_preflight,
    summarize_run_result,
    summarize_syntax_verdict,
)
from commands.formal.receipt_writer import write_authoring_proof_receipt
from core.command import Command, CommandResult
from core.context import ExecutionContext
from core.errors import UsageError
from lib.formal.lean_runner import (
    DEFAULT_BV_CERT_TIMEOUT_SEC,
    DEFAULT_LEAN_TIMEOUT_SEC,
    DEFAULT_MAX_HEARTBEATS,
    LeanDifferentialRequest,
    LeanEquivalenceRequest,
    LeanStandaloneRequest,
)

_STRING_SPEC_ARGS: tuple[tuple[str, str], ...] = (
    ("--precond-name", "Lean precondition declaration name (diff/equiv)"),
    ("--postcond-name", "Lean postcondition declaration name (differential)"),
    ("--buggy-step-name", "Lean buggy step function name (differential)"),
    ("--fixed-step-name", "Lean fixed step function name (differential)"),
    ("--old-step-name", "Lean pre-refactor step function name (equivalence)"),
    ("--new-step-name", "Lean post-refactor step function name (equivalence)"),
    ("--theorem-name", "Primary Lean theorem declaration name to check"),
    ("--witness-name", "Lean non-vacuity witness theorem name"),
    ("--counterexample-name",
     "Lean buggy-model counterexample theorem name (differential)"),
    ("--witnesses-file",
     "JSON file defining sensitivity, cardinality, and reset witnesses"),
    ("--lean-bin", "Explicit path to the lean executable"),
    ("--toolchain-cache-dir", "Override local toolchain cache directory"),
)

_APPEND_SPEC_ARGS: tuple[tuple[str, str], ...] = (
    ("--target-name",
     "Additional Lean declaration name to audit in standalone mode"),
    ("--witness-arg", "Ground argument applied to the witness obligation"),
    ("--counterexample-arg",
     "Ground argument applied to the counterexample obligation"),
    ("--extra-print-name",
     "Additional Lean symbol inspected via #print axioms"),
    ("--helper-bv-normalize",
     "Helper declaration normalized for bitvector proofs"),
    ("--extra-lean-arg", "Additional CLI argument forwarded to lean"),
    ("--lean-path", "Additional LEAN_PATH library directory (repeatable)"),
)

_FLAG_SPEC_ARGS: tuple[tuple[str, str], ...] = (
    ("--witness-is-existential",
     "Interpret the witness theorem as an existential statement"),
    ("--counterexample-is-existential",
     "Interpret the counterexample theorem as an existential statement"),
    ("--forbid-constant-state-reset",
     "Reject constant-state-reset specs during syntax preflight"),
    ("--require-witness-saturation",
     "Require witness saturation checks during Lean verification"),
    ("--allow-and-intro-root",
     "Permit And.intro at the root of witness proof terms"),
    ("--no-require-sensitivity-witnesses",
     "Skip sensitivity witness checks (incompatible with --write-receipt)"),
    ("--no-require-cardinality-witnesses",
     "Skip 4-witness cardinality checks (incompatible with --write-receipt)"),
    ("--raise-on-inconclusive",
     "Raise FormalGateError when Lean returns an inconclusive status"),
    ("--download", "Download pinned Lean 4 archive from GCS if uncached"),
)


def _validate_receipt_mode(args: argparse.Namespace) -> None:
    if not args.write_receipt:
        return
    if args.syntax_only:
        raise UsageError(
            "--write-receipt cannot be combined with --syntax-only.",
            remediation=(
                "Run full Lean compilation (`verify-lean` without "
                "`--syntax-only`) before writing a cached proof receipt."),
        )
    if str(args.mode) == "standalone":
        raise UsageError(
            "--write-receipt is not permitted with --mode standalone.",
            remediation=(
                "Run `--mode differential` or `--mode equivalence` to emit "
                "a cached authoring proof receipt."),
        )
    if (args.no_require_sensitivity_witnesses or
            args.no_require_cardinality_witnesses):
        raise UsageError(
            "--write-receipt cannot be combined with "
            "--no-require-sensitivity-witnesses or "
            "--no-require-cardinality-witnesses.",
            remediation=(
                "Keep sensitivity and cardinality witness checks enabled when "
                "writing an authoring proof receipt."),
        )


def _build_lean_request(args: argparse.Namespace) -> LeanProofRequest:
    mode = str(args.mode)
    sens, card, reset_w = (), (), None
    if args.witnesses_file:
        witness_payload = parse_strict_json_file(args.witnesses_file,
                                                 label="witnesses file")
        sens, card, reset_w = parse_witness_bundle(witness_payload)
    if mode == "differential":
        required = (
            ("--precond-name", args.precond_name),
            ("--postcond-name", args.postcond_name),
            ("--buggy-step-name", args.buggy_step_name),
            ("--fixed-step-name", args.fixed_step_name),
            ("--theorem-name", args.theorem_name),
            ("--witness-name", args.witness_name),
            ("--counterexample-name", args.counterexample_name),
        )
        missing = [flag for flag, val in required if not val]
        if missing:
            raise UsageError(
                f"Differential mode missing required flags: {', '.join(missing)}.",
                remediation=
                "Supply all Lean declaration names for differential mode.",
            )
        return LeanDifferentialRequest(
            precond_name=args.precond_name,
            postcond_name=args.postcond_name,
            buggy_step_name=args.buggy_step_name,
            fixed_step_name=args.fixed_step_name,
            theorem_name=args.theorem_name,
            witness_name=args.witness_name,
            counterexample_name=args.counterexample_name,
            witness_args=tuple(args.witness_arg or ()),
            witness_is_existential=bool(args.witness_is_existential),
            counterexample_args=tuple(args.counterexample_arg or ()),
            counterexample_is_existential=bool(
                args.counterexample_is_existential),
            sensitivity_witnesses=sens,
            cardinality_witnesses=card,
            reset_witness=reset_w,
            extra_print_names=tuple(args.extra_print_name or ()),
            helper_bv_normalize_names=tuple(args.helper_bv_normalize or ()),
            allow_constant_state_reset=not bool(
                args.forbid_constant_state_reset),
            require_witness_saturation=bool(args.require_witness_saturation),
            allow_and_intro_root=bool(args.allow_and_intro_root),
        )
    if mode == "equivalence":
        required = (
            ("--precond-name", args.precond_name),
            ("--old-step-name", args.old_step_name),
            ("--new-step-name", args.new_step_name),
            ("--theorem-name", args.theorem_name),
            ("--witness-name", args.witness_name),
        )
        missing = [flag for flag, val in required if not val]
        if missing:
            raise UsageError(
                f"Equivalence mode missing required flags: {', '.join(missing)}.",
                remediation=
                "Supply all Lean declaration names for equivalence mode.",
            )
        return LeanEquivalenceRequest(
            precond_name=args.precond_name,
            old_step_name=args.old_step_name,
            new_step_name=args.new_step_name,
            theorem_name=args.theorem_name,
            witness_name=args.witness_name,
            witness_args=tuple(args.witness_arg or ()),
            witness_is_existential=bool(args.witness_is_existential),
            sensitivity_witnesses=sens,
            cardinality_witnesses=card,
            extra_print_names=tuple(args.extra_print_name or ()),
            helper_bv_normalize_names=tuple(args.helper_bv_normalize or ()),
            require_witness_saturation=bool(args.require_witness_saturation),
            allow_and_intro_root=bool(args.allow_and_intro_root),
        )
    return LeanStandaloneRequest(
        target_names=tuple(args.target_name or ()),
        theorem_name=args.theorem_name,
        witness_name=args.witness_name,
        require_witness_saturation=bool(args.require_witness_saturation),
        allow_and_intro_root=bool(args.allow_and_intro_root),
    )


class FormalVerifyLeanCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Validates a Lean 4 spec via `lean_syntax_oracle` and `LeanRunner`."""

    name = "verify-lean"
    help_text = "Verify a Lean 4 formal spec (syntax preflight + proof kernel)"
    description = (
        "Run the lean_syntax_oracle preflight and (unless --syntax-only is set) "
        "compile and verify a Lean 4 specification using LeanRunner.")

    def __init__(
        self,
        *,
        resolver_factory: ResolverFactory | None = None,
        runner_factory: LeanRunnerFactory | None = None,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._resolver_factory = resolver_factory
        self._runner_factory = runner_factory or make_lean_runner
        self._provider_factory = provider_factory

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--spec",
            required=True,
            help="Path to the .lean specification file",
        )
        parser.add_argument(
            "--mode",
            choices=("differential", "equivalence", "standalone"),
            default="standalone",
            help="Proof verification mode (default: standalone)",
        )
        parser.add_argument(
            "--syntax-only",
            action="store_true",
            default=False,
            help="Run only lean_syntax_oracle preflight without compiling",
        )
        for flag, help_text in _STRING_SPEC_ARGS:
            parser.add_argument(flag, default=None, help=help_text)
        for flag, help_text in _APPEND_SPEC_ARGS:
            parser.add_argument(flag, action="append", default=[], help=help_text)
        for flag, help_text in _FLAG_SPEC_ARGS:
            parser.add_argument(flag,
                                action="store_true",
                                default=False,
                                help=help_text)
        parser.add_argument(
            "--timeout-sec",
            type=float,
            default=DEFAULT_LEAN_TIMEOUT_SEC,
            help=("Lean compilation timeout in seconds "
                  f"(default: {DEFAULT_LEAN_TIMEOUT_SEC})"),
        )
        parser.add_argument(
            "--bv-cert-timeout-sec",
            type=float,
            default=DEFAULT_BV_CERT_TIMEOUT_SEC,
            help=("Bitvector certificate timeout in seconds "
                  f"(default: {DEFAULT_BV_CERT_TIMEOUT_SEC})"),
        )
        parser.add_argument(
            "--max-heartbeats",
            type=int,
            default=DEFAULT_MAX_HEARTBEATS,
            help=("Maximum Lean kernel heartbeats "
                  f"(default: {DEFAULT_MAX_HEARTBEATS})"),
        )
        add_receipt_write_flags(parser, include_proof_mode=False)

    def _resolve_lean_paths(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> tuple[str, tuple[str, ...]]:
        extra_paths = tuple(str(p) for p in (args.lean_path or ()) if str(p))
        if args.lean_bin:
            return os.fspath(args.lean_bin), extra_paths
        allow_dl = bool(args.download)
        resolver = resolve_toolchain(
            ctx,
            cache_dir=args.toolchain_cache_dir,
            allow_download=allow_dl,
            resolver_factory=self._resolver_factory,
        )
        lean_res = resolver.resolve_lean(allow_download=allow_dl)
        paths = tuple(dict.fromkeys([lean_res.lib_dir, *extra_paths]))
        return lean_res.lean_bin, paths

    def execute(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> CommandResult[dict[str, Any]]:
        _validate_receipt_mode(args)
        timeout = validate_positive_float(args.timeout_sec,
                                          label="--timeout-sec")
        bv_timeout = validate_positive_float(args.bv_cert_timeout_sec,
                                             label="--bv-cert-timeout-sec")
        heartbeats = validate_positive_int(args.max_heartbeats,
                                           label="--max-heartbeats")
        spec_path, source = read_bounded_text_file(args.spec, label="lean spec")
        request = _build_lean_request(args)
        syntax_verdict = run_syntax_preflight(source, request)
        syntax_dict = summarize_syntax_verdict(syntax_verdict)
        if args.syntax_only:
            payload: dict[str, Any] = {
                "mode": args.mode,
                "syntax_only": True,
                "passed": True,
                "spec_path": str(spec_path),
                "syntax_verdict": syntax_dict,
            }
            return CommandResult.success(
                payload,
                action="formal verify-lean",
                summary=f"Lean syntax preflight passed ({spec_path.name})",
            )
        lean_bin, lean_path = self._resolve_lean_paths(args, ctx)
        runner = self._runner_factory(lean_bin, lean_path, ctx.process_runner)
        common_kw: dict[str, Any] = {
            "extra_lean_args": tuple(args.extra_lean_arg or ()),
            "timeout_sec": timeout,
            "bv_cert_timeout_sec": bv_timeout,
            "max_heartbeats": heartbeats,
            "raise_on_inconclusive": bool(args.raise_on_inconclusive),
        }
        witness_kw: dict[str, Any] = {
            "require_sensitivity_witnesses":
                not bool(args.no_require_sensitivity_witnesses),
            "require_cardinality_witnesses":
                not bool(args.no_require_cardinality_witnesses),
        }
        if isinstance(request, LeanDifferentialRequest):
            raw = runner.run_differential(spec_path, request, **common_kw,
                                          **witness_kw)
        elif isinstance(request, LeanEquivalenceRequest):
            raw = runner.run_equivalence(spec_path, request, **common_kw,
                                         **witness_kw)
        else:
            raw = runner.run_standalone(spec_path, request, **common_kw)
        result_dict = summarize_run_result(raw, str(spec_path))
        status_s = str(result_dict.get("status", "unknown"))
        passed = (bool(result_dict.get("passed", False)) and
                  status_s in ("verified", "passed"))
        is_reset = bool(
            result_dict.get("is_constant_state_reset") or
            syntax_verdict.is_constant_state_reset)
        has_restr = bool(
            result_dict.get("has_domain_restriction") or
            syntax_verdict.has_domain_restriction)
        out: dict[str, Any] = {
            "mode": args.mode,
            "syntax_only": False,
            "lean_bin": lean_bin,
            "lean_path": list(lean_path),
            "syntax_verdict": syntax_dict,
            "result": result_dict,
            "status": status_s,
            "passed": passed,
        }
        if not passed:
            return CommandResult.failure(
                f"Lean verification returned status={status_s} ({spec_path.name})",
                data=out,
                action="formal verify-lean",
            )
        if args.write_receipt:
            default_mode = ("equivalence_proof" if args.mode == "equivalence"
                            else "state_transition_proof")
            opts = receipt_options_from_args(
                args,
                proof_mode=default_mode,
                is_constant_state_reset=is_reset,
                has_domain_restriction=has_restr,
                default_artifacts=(str(spec_path),),
            )
            out["receipt"] = write_authoring_proof_receipt(
                ctx,
                engine="lean",
                options=opts,
                metadata={
                    "mode": args.mode,
                    "status": status_s,
                },
                provider_factory=self._provider_factory,
            )
        return CommandResult.success(
            out,
            action="formal verify-lean",
            summary=f"Lean {args.mode} check passed ({spec_path.name})",
        )
