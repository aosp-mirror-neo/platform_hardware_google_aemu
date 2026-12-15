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
"""Shared two-module `.olean` -> harness -> `bv_decide` pipeline driver."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from core.process import ProcessRunner
from lib.formal.lean_runner_exec import (
    LeanStageContext,
    run_bv_cert_stage,
    run_compile_stage,
    run_harness_stage,
)
from lib.formal.lean_runner_io import build_lean_env, lean_scratch_dir
from lib.formal.lean_runner_requests import (
    LeanCardinalityWitness,
    LeanResetWitness,
    LeanSensitivityWitness,
)
from lib.formal.lean_runner_types import LeanHarnessSpec, LeanRunResult
from lib.formal.lean_runner_verify import (
    ensure_printed_names_present,
    filter_trivial_true_precond_prints,
    finalize_lean_run_result,
    reconcile_elaborated_verdict,
    verify_bridge_telescopes,
    verify_harness_axioms,
)
from lib.formal.lean_syntax_oracle import (
    LeanSyntaxVerdict,
    validate_lean_print_bundle,
)

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

PrintEvaluator = Callable[[str, Mapping[str, str], str], LeanSyntaxVerdict]


@dataclass(frozen=True)
class LeanPipelineConfig:
    """Internal immutable snapshot configuring one pipeline execution."""

    runner: ProcessRunner
    lean_bin: str
    lean_path: tuple[str, ...]
    base_env: Mapping[str, str] | None
    inherit_env_lean_path: bool
    require_olean_output: bool
    timeout_sec: float
    bv_cert_timeout_sec: float
    max_heartbeats: int
    bv_cert_max_heartbeats: int
    bv_cert_max_rec_depth: int
    extra_args: tuple[str, ...]


def execute_lean_pipeline(
    cfg: LeanPipelineConfig,
    *,
    display_path: str,
    source: str,
    proof_mode: str,
    preflight: LeanSyntaxVerdict,
    harness: LeanHarnessSpec,
    precond_name: str | None,
    target_name: str | None,
    witness_name: str | None,
    require_witness_saturation: bool,
    allow_and_intro_root: bool,
    cert_target_theorems: Sequence[str],
    evaluate_prints: PrintEvaluator,
    raise_on_inconclusive: bool,
    sensitivity_witnesses: Sequence[LeanSensitivityWitness] = (),
    cardinality_witnesses: Sequence[LeanCardinalityWitness] = (),
    reset_witness: LeanResetWitness | None = None,
    fallback_reset_arg: str | None = None,
    require_sensitivity_witnesses: bool = True,
    require_cardinality_witnesses: bool = True,
) -> LeanRunResult:
    """Executes compile -> harness -> oracle re-check -> bv_cert in isolation."""
    with lean_scratch_dir() as scratch:
        env, lean_path_val = build_lean_env(
            scratch,
            cfg.lean_path,
            base_env=cfg.base_env,
            inherit_env_lean_path=cfg.inherit_env_lean_path)
        ctx = LeanStageContext(runner=cfg.runner,
                               lean_bin=cfg.lean_bin,
                               scratch_dir=scratch,
                               display_path=display_path,
                               env=env,
                               lean_path_val=lean_path_val)
        c_rec = run_compile_stage(ctx,
                                  spec_source=source,
                                  timeout_sec=cfg.timeout_sec,
                                  max_heartbeats=cfg.max_heartbeats,
                                  extra_args=cfg.extra_args,
                                  require_olean_output=cfg.require_olean_output)
        h_rec, parsed, has_h_olean = run_harness_stage(
            ctx,
            harness=harness,
            timeout_sec=cfg.timeout_sec,
            max_heartbeats=cfg.max_heartbeats,
            extra_args=cfg.extra_args,
            require_olean_output=cfg.require_olean_output)
        ensure_printed_names_present(parsed, harness.printed_names)
        if harness.bridge_theorem_names:
            verify_bridge_telescopes(parsed.parsed_decls,
                                     harness.bridge_theorem_names,
                                     domain_arity=preflight.domain_arity)
        ax_map, bv_axioms = verify_harness_axioms(parsed.axioms_stdout,
                                                  harness.axiom_target_names)
        bundle_in = (filter_trivial_true_precond_prints(parsed.print_outputs,
                                                        precond_name)
                     if precond_name is not None else parsed.print_outputs)
        bundle_v = validate_lean_print_bundle(
            bundle_in,
            axioms_stdout=parsed.axioms_stdout,
            target_name=target_name,
            witness_name=witness_name,
            require_witness_saturation=require_witness_saturation,
            allow_and_intro_root=allow_and_intro_root)
        bundle_v.raise_for_errors()
        print_v = evaluate_prints(source, parsed.print_outputs,
                                  parsed.axioms_stdout)
        print_v.raise_for_errors()
        reconcile_elaborated_verdict(
            preflight=preflight,
            print_verdict=print_v,
            harness=harness,
            parsed_decls=parsed.parsed_decls,
            sensitivity_witnesses=sensitivity_witnesses,
            cardinality_witnesses=cardinality_witnesses,
            reset_witness=reset_witness,
            fallback_reset_arg=fallback_reset_arg,
            require_sensitivity=require_sensitivity_witnesses,
            require_cardinality=require_cardinality_witnesses)
        eff_targets: tuple[str, ...] = tuple(
            dict.fromkeys((
                *cert_target_theorems,
                *(harness.axiom_target_names if has_h_olean else ()),
            )))
        bv_res = run_bv_cert_stage(ctx,
                                   bv_axioms=bv_axioms,
                                   target_theorems=eff_targets,
                                   include_harness_module=has_h_olean,
                                   timeout_sec=cfg.bv_cert_timeout_sec,
                                   max_heartbeats=cfg.bv_cert_max_heartbeats,
                                   max_rec_depth=cfg.bv_cert_max_rec_depth)
    return finalize_lean_run_result(lean_bin=cfg.lean_bin,
                                    display_path=display_path,
                                    proof_mode=proof_mode,
                                    compile_rec=c_rec,
                                    harness_rec=h_rec,
                                    harness=harness,
                                    parsed=parsed,
                                    preflight=preflight,
                                    print_verdict=print_v,
                                    bundle_verdict=bundle_v,
                                    axiom_map=ax_map,
                                    bv_axioms=bv_axioms,
                                    bv_result=bv_res,
                                    raise_on_inconclusive=raise_on_inconclusive)
