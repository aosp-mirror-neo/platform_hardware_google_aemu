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
"""`LeanRunner`: two-module `.olean` Lean 4 proof runner and public facade."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from typing import Final

from core.process import ProcessRunner, SubprocessRunner
from lib.formal.lean_bv_cert import (
    build_bv_cert_check_source,
    is_heartbeat_exhaustion_text,
)
from lib.formal.lean_bv_cert_parser import parse_bv_cert_output
from lib.formal.lean_harness_gen import (
    build_differential_harness,
    build_equivalence_harness,
    build_standalone_harness,
)
from lib.formal.lean_harness_validate import (
    validate_lean_ground_term,
    validate_lean_identifier,
)
from lib.formal.lean_runner_args import (
    validate_extra_lean_args,
    validate_positive_int,
    validate_timeout_sec,
)
from lib.formal.lean_runner_io import (
    read_lean_spec_file,
    validate_lean_bin,
    validate_lean_paths,
)
from lib.formal.lean_runner_output import (
    ParsedHarnessOutput,
    parse_harness_stdout,
)
from lib.formal.lean_runner_pipeline import (
    LeanPipelineConfig,
    execute_lean_pipeline,
)
from lib.formal.lean_runner_requests import (
    LeanCardinalityWitness,
    LeanDifferentialRequest,
    LeanEquivalenceRequest,
    LeanResetWitness,
    LeanSensitivityWitness,
    LeanStandaloneRequest,
)
from lib.formal.lean_runner_types import (
    BV_CERT_FAIL_TAG,
    BV_CERT_INCONCLUSIVE_TAG,
    BV_CERT_MODULE,
    BV_CERT_OK_TAG,
    BV_CERT_SUMMARY_TAG,
    BvCertAxiomOutcome,
    BvCertCheckResult,
    BvCertStatus,
    DEFAULT_BV_CERT_MAX_HEARTBEATS,
    DEFAULT_BV_CERT_MAX_REC_DEPTH,
    DEFAULT_BV_CERT_TIMEOUT_SEC,
    DEFAULT_LEAN_TIMEOUT_SEC,
    DEFAULT_MAX_HEARTBEATS,
    DEFAULT_MAX_SPEC_BYTES,
    KERNEL_BRIDGE_NAMESPACE,
    LeanHarnessSpec,
    LeanInvocationRecord,
    LeanRunResult,
    LeanVerdictStatus,
    ORACLE_HARNESS_MODULE,
    SPEC_CANDIDATE_MODULE,
    SensitivityTactic,
)
from lib.formal.lean_runner_verify import (
    reject_initializer_attributes,
    reject_reserved_namespace,
)
from lib.formal.lean_syntax_oracle import (
    LeanProofMode,
    LeanSyntaxVerdict,
    analyze_lean_source,
    validate_lean_differential_spec,
    validate_lean_equivalence_spec,
)

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

__all__: Final[tuple[str, ...]] = tuple(
    ("BV_CERT_FAIL_TAG BV_CERT_INCONCLUSIVE_TAG BV_CERT_MODULE BV_CERT_OK_TAG "
     "BV_CERT_SUMMARY_TAG BvCertAxiomOutcome BvCertCheckResult BvCertStatus "
     "DEFAULT_BV_CERT_MAX_HEARTBEATS DEFAULT_BV_CERT_MAX_REC_DEPTH "
     "DEFAULT_BV_CERT_TIMEOUT_SEC DEFAULT_LEAN_TIMEOUT_SEC "
     "DEFAULT_MAX_HEARTBEATS DEFAULT_MAX_SPEC_BYTES KERNEL_BRIDGE_NAMESPACE "
     "LeanCardinalityWitness LeanDifferentialRequest LeanEquivalenceRequest "
     "LeanHarnessSpec LeanInvocationRecord LeanResetWitness LeanRunResult "
     "LeanRunner LeanSensitivityWitness LeanStandaloneRequest "
     "LeanVerdictStatus ORACLE_HARNESS_MODULE ParsedHarnessOutput "
     "SPEC_CANDIDATE_MODULE SensitivityTactic build_bv_cert_check_source "
     "build_differential_harness build_equivalence_harness "
     "build_standalone_harness is_heartbeat_exhaustion_text "
     "parse_bv_cert_output parse_harness_stdout validate_lean_ground_term "
     "validate_lean_identifier").split())


class LeanRunner:
    """Runs two-module `.olean`-isolated Lean 4 proofs via `ProcessRunner`."""

    def __init__(
        self,
        *,
        lean_bin: str | os.PathLike[str],
        lean_path: Sequence[str | os.PathLike[str]] = (),
        runner: ProcessRunner | None = None,
        timeout_sec: float = DEFAULT_LEAN_TIMEOUT_SEC,
        bv_cert_timeout_sec: float = DEFAULT_BV_CERT_TIMEOUT_SEC,
        max_heartbeats: int = DEFAULT_MAX_HEARTBEATS,
        bv_cert_max_heartbeats: int = DEFAULT_BV_CERT_MAX_HEARTBEATS,
        bv_cert_max_rec_depth: int = DEFAULT_BV_CERT_MAX_REC_DEPTH,
        max_spec_bytes: int = DEFAULT_MAX_SPEC_BYTES,
        inherit_env_lean_path: bool = False,
        allow_symlinks: bool = False,
        require_olean_output: bool = True,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        """Initializes `LeanRunner` with caller-supplied Lean executable/paths.

        Args:
          lean_bin: Path or command name of the `lean` compiler binary (caller-
            supplied; this module intentionally does not import `toolchains`).
          lean_path: Ordered sequence of toolchain `LEAN_PATH` entries (must
            not be a bare `str`/`bytes`/`PathLike`).
          runner: Optional `ProcessRunner` (defaults to `SubprocessRunner`).
          timeout_sec: Wall-clock timeout in seconds (> 0) for `compile` and
            `_OracleHarness` subprocesses (PGID-killed on expiry).
          bv_cert_timeout_sec: Wall-clock timeout in seconds (> 0) for
            `_BvCertEnvCheck.lean`.
          max_heartbeats: Positive Lean kernel heartbeat cap (`>= 1`).
          bv_cert_max_heartbeats: Positive heartbeat cap for `_BvCertEnvCheck`.
          bv_cert_max_rec_depth: Positive recursion depth cap for
            `_BvCertEnvCheck`.
          max_spec_bytes: Positive upper bound (bytes) when reading `.lean`.
          inherit_env_lean_path: Append ambient `LEAN_PATH` entries when True;
            default False isolates subprocess imports to `<scratch>` plus
            `lean_path`.
          allow_symlinks: Allow reading symlink `spec_path` entries when True;
            default False rejects symlinks via `lstat` and `O_NOFOLLOW`.
          require_olean_output: Require non-empty `.olean` output files from
            `compile` (and `_OracleHarness.olean` when `bv_decide` witnesses
            are emitted); default True fails closed against mock/no-op binaries.
          base_env: Optional replacement base env instead of `os.environ`.

        Raises:
          FormalGateError: On invalid `lean_bin`, `lean_path`, bounds, NUL
            bytes, or lone UTF-16 surrogates.
        """
        self._lean_bin = validate_lean_bin(lean_bin)
        self._lean_path = validate_lean_paths(lean_path)
        self._runner: ProcessRunner = (runner if runner is not None else
                                       SubprocessRunner())
        self._timeout_sec = validate_timeout_sec(timeout_sec,
                                                 name="timeout_sec")
        self._bv_cert_timeout_sec = validate_timeout_sec(
            bv_cert_timeout_sec, name="bv_cert_timeout_sec")
        self._max_heartbeats = validate_positive_int(max_heartbeats,
                                                     name="max_heartbeats")
        self._bv_cert_max_heartbeats = validate_positive_int(
            bv_cert_max_heartbeats, name="bv_cert_max_heartbeats")
        self._bv_cert_max_rec_depth = validate_positive_int(
            bv_cert_max_rec_depth, name="bv_cert_max_rec_depth")
        self._max_spec_bytes = validate_positive_int(max_spec_bytes,
                                                     name="max_spec_bytes")
        self._inherit_env_lean_path = bool(inherit_env_lean_path)
        self._allow_symlinks = bool(allow_symlinks)
        self._require_olean_output = bool(require_olean_output)
        self._base_env = dict(base_env) if base_env is not None else None

    @property
    def lean_bin(self) -> str:
        """Configured caller-supplied `lean` executable path or command."""
        return self._lean_bin

    @property
    def lean_path(self) -> tuple[str, ...]:
        """Configured caller-supplied `LEAN_PATH` entries."""
        return self._lean_path

    def _pipeline_config(
        self,
        timeout_sec: float | None,
        bv_cert_timeout_sec: float | None,
        max_heartbeats: int | None,
        extra_lean_args: Sequence[str],
    ) -> LeanPipelineConfig:
        eff_t = (self._timeout_sec if timeout_sec is None else
                 validate_timeout_sec(timeout_sec, name="timeout_sec"))
        eff_bv = (self._bv_cert_timeout_sec if bv_cert_timeout_sec is None else
                  validate_timeout_sec(bv_cert_timeout_sec,
                                       name="bv_cert_timeout_sec"))
        eff_hb = (self._max_heartbeats if max_heartbeats is None else
                  validate_positive_int(max_heartbeats, name="max_heartbeats"))
        return LeanPipelineConfig(
            runner=self._runner,
            lean_bin=self._lean_bin,
            lean_path=self._lean_path,
            base_env=self._base_env,
            inherit_env_lean_path=self._inherit_env_lean_path,
            require_olean_output=self._require_olean_output,
            timeout_sec=eff_t,
            bv_cert_timeout_sec=eff_bv,
            max_heartbeats=eff_hb,
            bv_cert_max_heartbeats=self._bv_cert_max_heartbeats,
            bv_cert_max_rec_depth=self._bv_cert_max_rec_depth,
            extra_args=validate_extra_lean_args(extra_lean_args),
        )

    def run_differential(
        self,
        spec_path: str | os.PathLike[str],
        request: LeanDifferentialRequest,
        *,
        extra_lean_args: Sequence[str] = (),
        timeout_sec: float | None = None,
        bv_cert_timeout_sec: float | None = None,
        max_heartbeats: int | None = None,
        require_sensitivity_witnesses: bool = True,
        require_cardinality_witnesses: bool = True,
        raise_on_inconclusive: bool = False,
    ) -> LeanRunResult:
        """Verifies a shared-`(P, R)` `state_transition_proof` `.lean` spec.

        Returns `LeanRunResult` with `status == PASSED`, or
        `INCONCLUSIVE_BOUNDARY` when `_BvCertEnvCheck` hits deterministic
        heartbeat/recursion exhaustion (unless `raise_on_inconclusive=True`).
        Raises `FormalGateError` on invalid paths/args, reserved namespace
        collisions, missing/exclusive `witness_args`/`counterexample_args`,
        timeouts, compile/harness errors, disallowed axioms, or failed
        `bv_decide` certification.
        """
        cfg = self._pipeline_config(timeout_sec, bv_cert_timeout_sec,
                                    max_heartbeats, extra_lean_args)
        display_path, source = read_lean_spec_file(
            spec_path,
            max_bytes=self._max_spec_bytes,
            allow_symlinks=self._allow_symlinks)
        reject_reserved_namespace(source, display_path=display_path)
        reject_initializer_attributes(source, display_path=display_path)

        def eval_diff(src: str, prints: Mapping[str, str] | None, ax: str,
                      sat: bool) -> LeanSyntaxVerdict:
            return validate_lean_differential_spec(
                src,
                precond_name=request.precond_name,
                postcond_name=request.postcond_name,
                buggy_step_name=request.buggy_step_name,
                fixed_step_name=request.fixed_step_name,
                theorem_name=request.theorem_name,
                witness_name=request.witness_name,
                counterexample_name=request.counterexample_name,
                print_outputs=prints,
                axioms_stdout=ax,
                allow_constant_state_reset=request.allow_constant_state_reset,
                require_witness_saturation=sat)

        preflight = eval_diff(source, None, "", False)
        preflight.raise_for_errors()
        harness = build_differential_harness(
            request,
            preflight,
            max_heartbeats=cfg.max_heartbeats,
            require_sensitivity_witnesses=require_sensitivity_witnesses,
            require_cardinality_witnesses=require_cardinality_witnesses)
        fb = request.witness_args[0] if len(request.witness_args) == 1 else None
        eff_sat = (request.require_witness_saturation and
                   not request.allow_and_intro_root)
        return execute_lean_pipeline(
            cfg,
            display_path=display_path,
            source=source,
            proof_mode=LeanProofMode.STATE_TRANSITION.value,
            preflight=preflight,
            harness=harness,
            precond_name=request.precond_name,
            target_name=request.theorem_name,
            witness_name=request.witness_name,
            require_witness_saturation=request.require_witness_saturation,
            allow_and_intro_root=request.allow_and_intro_root,
            cert_target_theorems=(request.theorem_name, request.witness_name,
                                  request.counterexample_name),
            evaluate_prints=lambda s, p, ax: eval_diff(s, p, ax, eff_sat),
            raise_on_inconclusive=raise_on_inconclusive,
            sensitivity_witnesses=request.sensitivity_witnesses,
            cardinality_witnesses=request.cardinality_witnesses,
            reset_witness=request.reset_witness,
            fallback_reset_arg=fb,
            require_sensitivity_witnesses=require_sensitivity_witnesses,
            require_cardinality_witnesses=require_cardinality_witnesses)

    def run_equivalence(
        self,
        spec_path: str | os.PathLike[str],
        request: LeanEquivalenceRequest,
        *,
        extra_lean_args: Sequence[str] = (),
        timeout_sec: float | None = None,
        bv_cert_timeout_sec: float | None = None,
        max_heartbeats: int | None = None,
        require_sensitivity_witnesses: bool = True,
        require_cardinality_witnesses: bool = True,
        raise_on_inconclusive: bool = False,
    ) -> LeanRunResult:
        """Verifies an `equivalence_proof` (`old_step = new_step`) `.lean` spec.

        Returns `LeanRunResult` (`PASSED` or `INCONCLUSIVE_BOUNDARY` unless
        `raise_on_inconclusive=True`). Raises `FormalGateError` on all hard gate
        failures, timeouts, invalid witnesses, or disallowed axioms.
        """
        cfg = self._pipeline_config(timeout_sec, bv_cert_timeout_sec,
                                    max_heartbeats, extra_lean_args)
        display_path, source = read_lean_spec_file(
            spec_path,
            max_bytes=self._max_spec_bytes,
            allow_symlinks=self._allow_symlinks)
        reject_reserved_namespace(source, display_path=display_path)
        reject_initializer_attributes(source, display_path=display_path)

        def eval_equiv(src: str, prints: Mapping[str, str] | None, ax: str,
                       sat: bool) -> LeanSyntaxVerdict:
            return validate_lean_equivalence_spec(
                src,
                precond_name=request.precond_name,
                old_step_name=request.old_step_name,
                new_step_name=request.new_step_name,
                theorem_name=request.theorem_name,
                witness_name=request.witness_name,
                print_outputs=prints,
                axioms_stdout=ax,
                require_witness_saturation=sat)

        preflight = eval_equiv(source, None, "", False)
        preflight.raise_for_errors()
        harness = build_equivalence_harness(
            request,
            preflight,
            max_heartbeats=cfg.max_heartbeats,
            require_sensitivity_witnesses=require_sensitivity_witnesses,
            require_cardinality_witnesses=require_cardinality_witnesses)
        eff_sat = (request.require_witness_saturation and
                   not request.allow_and_intro_root)
        return execute_lean_pipeline(
            cfg,
            display_path=display_path,
            source=source,
            proof_mode=LeanProofMode.EQUIVALENCE.value,
            preflight=preflight,
            harness=harness,
            precond_name=request.precond_name,
            target_name=request.theorem_name,
            witness_name=request.witness_name,
            require_witness_saturation=request.require_witness_saturation,
            allow_and_intro_root=request.allow_and_intro_root,
            cert_target_theorems=(request.theorem_name, request.witness_name),
            evaluate_prints=lambda s, p, ax: eval_equiv(s, p, ax, eff_sat),
            raise_on_inconclusive=raise_on_inconclusive,
            sensitivity_witnesses=request.sensitivity_witnesses,
            cardinality_witnesses=request.cardinality_witnesses,
            require_sensitivity_witnesses=require_sensitivity_witnesses,
            require_cardinality_witnesses=require_cardinality_witnesses)

    def run_standalone(
        self,
        spec_path: str | os.PathLike[str],
        request: LeanStandaloneRequest,
        *,
        extra_lean_args: Sequence[str] = (),
        timeout_sec: float | None = None,
        bv_cert_timeout_sec: float | None = None,
        max_heartbeats: int | None = None,
        raise_on_inconclusive: bool = False,
    ) -> LeanRunResult:
        """Runs two-module `.olean` isolation on a standalone Lean spec.

        Returns `LeanRunResult` (`PASSED` or `INCONCLUSIVE_BOUNDARY` unless
        `raise_on_inconclusive=True`). Raises `FormalGateError` on invalid
        paths/args, compiler/harness errors, or axiom/syntax violations.
        """
        cfg = self._pipeline_config(timeout_sec, bv_cert_timeout_sec,
                                    max_heartbeats, extra_lean_args)
        display_path, source = read_lean_spec_file(
            spec_path,
            max_bytes=self._max_spec_bytes,
            allow_symlinks=self._allow_symlinks)
        reject_reserved_namespace(source, display_path=display_path)
        reject_initializer_attributes(source, display_path=display_path)
        preflight = analyze_lean_source(source)
        preflight.raise_for_errors()
        harness = build_standalone_harness(request,
                                           max_heartbeats=cfg.max_heartbeats)
        return execute_lean_pipeline(
            cfg,
            display_path=display_path,
            source=source,
            proof_mode=LeanProofMode.STANDALONE.value,
            preflight=preflight,
            harness=harness,
            precond_name=None,
            target_name=request.theorem_name,
            witness_name=request.witness_name,
            require_witness_saturation=request.require_witness_saturation,
            allow_and_intro_root=request.allow_and_intro_root,
            cert_target_theorems=harness.axiom_target_names,
            evaluate_prints=lambda s, p, ax: analyze_lean_source(
                s, print_outputs=p, axioms_stdout=ax),
            raise_on_inconclusive=raise_on_inconclusive)
