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
"""`TlcRunner`: PGID-isolated TLC2 model-checker driver and public facade."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import tempfile
from typing import Final

from core.errors import FormalGateError
from core.process import ProcessResult, ProcessRunner, SubprocessRunner
from lib.formal.tlc_ast import parse_tla_module
from lib.formal.tlc_cfg import META_TARGETS, TlcCfgSpec, parse_tlc_cfg
from lib.formal.tlc_cfg_policy import (
    assert_cfg_obligation_superset,
    assert_cfg_safe,
    render_companion_cfg,
)
from lib.formal.tlc_companion import (
    CompanionSpecBundle,
    build_companion_spec,
    fast_pass_coverage_result,
    plan_phase1_coverage,
    synthesize_all_vars_operator,
    verify_companion_coverage,
)
from lib.formal.tlc_io import (
    build_tlc_command,
    format_workers,
    load_differential_specs,
    load_local_module_graph,
    publish_staged_dot,
    read_required_text,
    resolve_paths,
    stage_companion_files,
    validate_differential_args,
    validate_max_heap_mb,
    validate_single_run_args,
    validate_timeout_sec,
)
from lib.formal.tlc_module_graph import collect_transitive_variables
from lib.formal.tlc_output import (
    TLC_EXIT_OK,
    TlcActionCoverage,
    TlcParsedOutput,
    TlcViolationKind,
    parse_tlc_output,
)
from lib.formal.tlc_spec_analysis import (
    DifferentialImpact,
    QuantifierMode,
    SharedEnvParityResult,
    analyze_differential_impact,
    assert_shared_tla_environment_defs,
)
from lib.formal.tlc_types import (
    LoadedTlaSpec,
    TlcCoverageCheckResult,
    TlcDifferentialResult,
    TlcRunResult,
)
from lib.formal.tlc_verdict import (
    assert_passing_non_vacuous,
    verify_expected_violation,
)

DEFAULT_TLC_TIMEOUT_SEC: Final[float] = 30.0
DEFAULT_MAX_HEAP_MB: Final[int] = 1024
DEFAULT_JVM_FLAGS: Final[tuple[str, ...]] = (
    "-XX:+UseParallelGC",
    "-XX:TieredStopAtLevel=1",
)

# Public facade surface (`from lib.formal.tlc_runner import *`). Low-level AST,
# lexer, scope, and exit-code helpers live in their zero-I/O `tlc_*` modules.
__all__ = tuple(
    ("CompanionSpecBundle DEFAULT_JVM_FLAGS DEFAULT_MAX_HEAP_MB "
     "DEFAULT_TLC_TIMEOUT_SEC DifferentialImpact LoadedTlaSpec META_TARGETS "
     "QuantifierMode SharedEnvParityResult TLC_EXIT_OK TlcActionCoverage "
     "TlcCfgSpec TlcCoverageCheckResult TlcDifferentialResult TlcParsedOutput "
     "TlcRunResult TlcRunner TlcViolationKind analyze_differential_impact "
     "assert_cfg_obligation_superset assert_cfg_safe "
     "assert_shared_tla_environment_defs build_companion_spec parse_tlc_cfg "
     "parse_tlc_output parse_tla_module render_companion_cfg "
     "synthesize_all_vars_operator verify_expected_violation").split())


class TlcRunner:
    """Executes `tlc2.TLC` via injected `ProcessRunner` with PGID reaping."""

    def __init__(
        self,
        *,
        java_bin: str | os.PathLike[str],
        tla2tools_jar: str | os.PathLike[str],
        runner: ProcessRunner | None = None,
        workers: int | str = 1,
        timeout_sec: float = DEFAULT_TLC_TIMEOUT_SEC,
        max_heap_mb: int = DEFAULT_MAX_HEAP_MB,
        jvm_flags: Sequence[str] = DEFAULT_JVM_FLAGS,
    ) -> None:
        java_s = os.fspath(java_bin).strip()
        jar_s = os.fspath(tla2tools_jar).strip()
        if not java_s:
            raise FormalGateError("java_bin must be a non-empty path.",
                                  remediation="Provide a valid `java` path.")
        if not jar_s:
            raise FormalGateError(
                "tla2tools_jar must be a non-empty path.",
                remediation="Provide a valid `tla2tools.jar` path.")
        self._java_bin = java_s
        self._jar_path = jar_s
        self._runner: ProcessRunner = (runner if runner is not None else
                                       SubprocessRunner())
        self._workers = format_workers(workers)
        self._timeout_sec = validate_timeout_sec(timeout_sec)
        self._max_heap_mb = validate_max_heap_mb(max_heap_mb)
        self._jvm_flags = tuple(str(f) for f in jvm_flags)

    def _invoke(
        self,
        *,
        tla_file: Path,
        cfg_file: Path,
        cwd: Path,
        search_dirs: Sequence[Path],
        workers: str,
        timeout_sec: float,
        cov_min: int,
        allow_deadlock: bool,
        staged_dot_path: Path | None,
        extra_args: Sequence[str],
    ) -> tuple[list[str], ProcessResult]:
        with tempfile.TemporaryDirectory(prefix="tlc_meta_") as tmp_dir:
            cmd = build_tlc_command(
                java_bin=self._java_bin,
                jar_path=self._jar_path,
                max_heap_mb=self._max_heap_mb,
                jvm_flags=self._jvm_flags,
                tla_file=tla_file,
                cfg_file=cfg_file,
                metadir=Path(tmp_dir) / "states",
                search_dirs=search_dirs,
                workers=workers,
                cov_min=cov_min,
                allow_deadlock=allow_deadlock,
                staged_dot_path=staged_dot_path,
                extra_args=extra_args,
            )
            proc = self._runner.run(cmd,
                                    cwd=cwd,
                                    timeout_sec=timeout_sec,
                                    check=False,
                                    kill_process_group=True)
        return cmd, proc

    def _execute_single(
        self,
        *,
        tla_file: Path,
        cfg_file: Path,
        cfg_spec: TlcCfgSpec,
        all_vars: tuple[str, ...],
        search_dirs: Sequence[Path],
        expect_violation: str | None,
        expect_deadlock: bool,
        allow_deadlock: bool,
        staged_dot_path: Path | None,
        cov_min: int,
        extra_args: tuple[str, ...],
        workers: str,
        timeout_sec: float,
        enforce_non_vacuous: bool,
        label: str,
    ) -> TlcRunResult:
        cmd, proc = self._invoke(tla_file=tla_file,
                                 cfg_file=cfg_file,
                                 cwd=tla_file.parent,
                                 search_dirs=search_dirs,
                                 workers=workers,
                                 timeout_sec=timeout_sec,
                                 cov_min=cov_min,
                                 allow_deadlock=allow_deadlock,
                                 staged_dot_path=staged_dot_path,
                                 extra_args=extra_args)
        parsed = parse_tlc_output(proc.stdout,
                                  proc.stderr,
                                  returncode=proc.returncode,
                                  timed_out=proc.timed_out)
        matched: str | None = None
        if expect_deadlock or expect_violation is not None:
            matched = verify_expected_violation(parsed,
                                                cfg_spec,
                                                target=expect_violation,
                                                expect_deadlock=expect_deadlock,
                                                label=label)
        elif enforce_non_vacuous:
            assert_passing_non_vacuous(parsed, label=label)
        elif parsed.timed_out or parsed.returncode != TLC_EXIT_OK:
            head = (parsed.error_lines[0] if parsed.error_lines else
                    ((proc.stderr or proc.stdout).strip().splitlines() or [""])[-1])
            msg = f" ({head[:200]})" if head else ""
            raise FormalGateError(
                f"{label}: TLC exited rc={parsed.returncode} "
                f"(timed_out={parsed.timed_out}){msg}.",
                remediation="Inspect TLC output for syntax or model errors.",
                details={"returncode": parsed.returncode, "error_lines": list(parsed.error_lines[:5])})
        return TlcRunResult.from_invocation(passed=True,
                                            command=cmd,
                                            duration_sec=proc.duration_sec,
                                            stdout=proc.stdout,
                                            stderr=proc.stderr,
                                            parsed=parsed,
                                            cfg=cfg_spec,
                                            matched_target=matched,
                                            all_variables=all_vars)

    def run_single(
        self,
        tla_path: str | os.PathLike[str],
        cfg_path: str | os.PathLike[str],
        *,
        expect_violation: str | None = None,
        expect_deadlock: bool = False,
        allow_deadlock: bool = False,
        module_search_paths: Sequence[str | os.PathLike[str]] = (),
        dump_dot_path: str | os.PathLike[str] | None = None,
        coverage_interval_min: int = 1,
        extra_tlc_args: Sequence[str] = (),
        timeout_sec: float | None = None,
        workers: int | str | None = None,
        enforce_non_vacuous: bool = True,
        label: str = "TLC",
    ) -> TlcRunResult:
        """Runs TLC on a single `.tla`/`.cfg` pair with sound gate checks."""
        cov_min, extra = validate_single_run_args(
            expect_violation=expect_violation,
            expect_deadlock=expect_deadlock,
            allow_deadlock=allow_deadlock,
            coverage_interval_min=coverage_interval_min,
            extra_tlc_args=extra_tlc_args,
        )
        eff_w = self._workers if workers is None else format_workers(workers)
        eff_t = (self._timeout_sec
                 if timeout_sec is None else validate_timeout_sec(timeout_sec))
        tla_f = Path(os.fspath(tla_path)).resolve()
        cfg_f = Path(os.fspath(cfg_path)).resolve()
        s_dirs = resolve_paths(module_search_paths)
        cfg_spec = parse_tlc_cfg(read_required_text(cfg_f, "TLC config"),
                                 source_name=cfg_f.name)
        assert_cfg_safe(cfg_spec,
                        allow_deadlock=allow_deadlock,
                        source_name=cfg_f.name)
        r_name, _, mods, _ = load_local_module_graph(tla_f, s_dirs)
        all_vars = collect_transitive_variables(r_name, mods)
        dest_dot = (Path(os.fspath(dump_dot_path)).resolve()
                    if dump_dot_path is not None else None)
        with tempfile.TemporaryDirectory(prefix="tlc_dot_") as dot_dir:
            staged = Path(dot_dir) / dest_dot.name if dest_dot else None
            res = self._execute_single(tla_file=tla_f,
                                       cfg_file=cfg_f,
                                       cfg_spec=cfg_spec,
                                       all_vars=all_vars,
                                       search_dirs=s_dirs,
                                       expect_violation=expect_violation,
                                       expect_deadlock=expect_deadlock,
                                       allow_deadlock=allow_deadlock,
                                       staged_dot_path=staged,
                                       cov_min=cov_min,
                                       extra_args=extra,
                                       workers=eff_w,
                                       timeout_sec=eff_t,
                                       enforce_non_vacuous=enforce_non_vacuous,
                                       label=label)
            if staged is not None and dest_dot is not None:
                kept = publish_staged_dot(staged, dest_dot)
                if kept is not None:
                    res = res.with_dot_path(kept)
        return res

    def _run_companion(
        self,
        *,
        bundle: CompanionSpecBundle,
        mod_paths: Mapping[str, Path],
        root_name: str,
        all_vars: tuple[str, ...],
        search_dirs: Sequence[Path],
        workers: str,
        timeout_sec: float,
    ) -> TlcRunResult:
        with tempfile.TemporaryDirectory(prefix="tlc_companion_") as cdir:
            root = Path(cdir)
            comp_tla, comp_cfg = stage_companion_files(
                root,
                module_name=bundle.module_name,
                tla_text=bundle.tla_text,
                cfg_text=bundle.cfg_text,
                mod_paths=mod_paths,
                root_name=root_name)
            cfg_spec = parse_tlc_cfg(bundle.cfg_text, source_name=comp_cfg.name)
            cmd, proc = self._invoke(tla_file=comp_tla,
                                     cfg_file=comp_cfg,
                                     cwd=root,
                                     search_dirs=(root, *search_dirs),
                                     workers=workers,
                                     timeout_sec=timeout_sec,
                                     cov_min=1,
                                     allow_deadlock=True,
                                     staged_dot_path=None,
                                     extra_args=())
        parsed = parse_tlc_output(proc.stdout,
                                  proc.stderr,
                                  returncode=proc.returncode,
                                  timed_out=proc.timed_out)
        if parsed.timed_out or parsed.returncode != TLC_EXIT_OK:
            detail = f": {parsed.error_lines[0]}" if parsed.error_lines else ""
            raise FormalGateError(
                f"Phase-2 companion check failed (rc={parsed.returncode}, "
                f"timed_out={parsed.timed_out}){detail}.",
                remediation="Inspect generated companion spec & TLC output.",
                details={"returncode": parsed.returncode})
        return TlcRunResult.from_invocation(passed=True,
                                            command=cmd,
                                            duration_sec=proc.duration_sec,
                                            stdout=proc.stdout,
                                            stderr=proc.stderr,
                                            parsed=parsed,
                                            cfg=cfg_spec,
                                            matched_target=None,
                                            all_variables=all_vars)

    def run_differential(
            self,
            *,
            buggy_tla: str | os.PathLike[str],
            buggy_cfg: str | os.PathLike[str],
            fixed_tla: str | os.PathLike[str],
            fixed_cfg: str | os.PathLike[str],
            target: str | None = None,
            expect_deadlock: bool = False,
            allow_deadlock: bool = False,
            require_target_in_cfg: bool = True,
            module_search_paths: Sequence[str | os.PathLike[str]] = (),
            dump_dot_path: str | os.PathLike[str] | None = None,
            timeout_sec: float | None = None,
            workers: int | str | None = None,
            enforce_env_parity: bool = True,
            allow_init_diff: bool = False,
            allowed_differing_ops: Sequence[str] = (),
    ) -> TlcDifferentialResult:
        """Runs differential `Buggy` (fails) vs `Fixed` (passes) TLC check."""
        validate_differential_args(
            target=target,
            expect_deadlock=expect_deadlock,
            allow_deadlock=allow_deadlock,
        )
        eff_w = self._workers if workers is None else format_workers(workers)
        eff_t = (self._timeout_sec
                 if timeout_sec is None else validate_timeout_sec(timeout_sec))
        b_tla, b_cfg_p, f_tla, f_cfg_p = resolve_paths(
            (buggy_tla, buggy_cfg, fixed_tla, fixed_cfg))
        s_dirs = resolve_paths(module_search_paths)
        b_spec, f_spec, f_paths = load_differential_specs(
            buggy_tla=b_tla,
            buggy_cfg=b_cfg_p,
            fixed_tla=f_tla,
            fixed_cfg=f_cfg_p,
            search_dirs=s_dirs,
            target=target,
            allow_deadlock=allow_deadlock,
            require_target_in_cfg=(require_target_in_cfg and
                                   not expect_deadlock),
        )
        env_parity = (assert_shared_tla_environment_defs(
            b_spec.modules,
            b_spec.cfg,
            f_spec.modules,
            f_spec.cfg,
            buggy_root_module=b_spec.root_module,
            fixed_root_module=f_spec.root_module,
            allowed_differing_ops=frozenset(allowed_differing_ops),
            allow_init_diff=allow_init_diff) if enforce_env_parity else None)
        impact = analyze_differential_impact(
            b_spec.modules,
            b_spec.cfg,
            f_spec.modules,
            f_spec.cfg,
            buggy_root_module=b_spec.root_module,
            fixed_root_module=f_spec.root_module)
        buggy_res = self._execute_single(
            tla_file=b_tla,
            cfg_file=b_cfg_p,
            cfg_spec=b_spec.cfg,
            all_vars=b_spec.variables,
            search_dirs=s_dirs,
            expect_violation=None if expect_deadlock else target,
            expect_deadlock=expect_deadlock,
            allow_deadlock=allow_deadlock,
            staged_dot_path=None,
            cov_min=1,
            extra_args=(),
            workers=eff_w,
            timeout_sec=eff_t,
            enforce_non_vacuous=False,
            label="Buggy")
        dest_dot = (Path(os.fspath(dump_dot_path)).resolve()
                    if dump_dot_path is not None else None)
        with tempfile.TemporaryDirectory(prefix="tlc_dot_") as dot_dir:
            staged = Path(dot_dir) / dest_dot.name if dest_dot else None
            fixed_res = self._execute_single(tla_file=f_tla,
                                             cfg_file=f_cfg_p,
                                             cfg_spec=f_spec.cfg,
                                             all_vars=f_spec.variables,
                                             search_dirs=s_dirs,
                                             expect_violation=None,
                                             expect_deadlock=False,
                                             allow_deadlock=allow_deadlock,
                                             staged_dot_path=staged,
                                             cov_min=1,
                                             extra_args=(),
                                             workers=eff_w,
                                             timeout_sec=eff_t,
                                             enforce_non_vacuous=True,
                                             label="Fixed")
            plan = plan_phase1_coverage(impact, fixed_res.coverage)
            comp_res: TlcRunResult | None = None
            if not plan.companion_targets and not plan.companion_var_targets:
                cov_check = fast_pass_coverage_result(impact, plan)
            else:
                bundle = build_companion_spec(
                    f_spec.raw_source,
                    f_spec.modules[f_spec.root_module],
                    f_spec.cfg,
                    init_op=impact.fixed_init_op,
                    next_op=impact.fixed_next_op,
                    target_disjuncts=plan.companion_targets,
                    var_progress_targets=plan.companion_var_targets,
                    variables=impact.all_variables,
                    existing_op_names=frozenset(f_spec.operators.keys()))
                comp_res = self._run_companion(bundle=bundle,
                                               mod_paths=f_paths,
                                               root_name=f_spec.root_module,
                                               all_vars=impact.all_variables,
                                               search_dirs=(f_tla.parent,
                                                            *s_dirs),
                                               workers=eff_w,
                                               timeout_sec=eff_t)
                cov_check = verify_companion_coverage(impact, plan, bundle,
                                                      comp_res.coverage)
            if staged is not None and dest_dot is not None:
                kept = publish_staged_dot(staged, dest_dot)
                if kept is not None:
                    fixed_res = fixed_res.with_dot_path(kept)
        return TlcDifferentialResult(
            passed=True,
            target="DEADLOCK" if expect_deadlock else target,
            buggy=buggy_res,
            fixed=fixed_res,
            companion=comp_res,
            impact=impact,
            coverage_check=cov_check,
            env_parity=env_parity)
