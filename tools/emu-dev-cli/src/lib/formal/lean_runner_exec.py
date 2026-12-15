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
"""Subprocess stage executors (`compile`, `harness`, `bv_cert`) for Lean."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from core.errors import FormalGateError
from core.process import ProcessResult, ProcessRunner
from lib.formal.lean_bv_cert import build_bv_cert_check_source
from lib.formal.lean_bv_cert_parser import parse_bv_cert_output
from lib.formal.lean_runner_io import (
    build_bv_cert_command,
    build_compile_command,
    build_harness_command,
    stage_lean_file,
)
from lib.formal.lean_runner_output import (
    ParsedHarnessOutput,
    clip_diagnostic_text,
    extract_lean_diagnostics,
    format_diagnostic_preview,
    parse_harness_stdout,
)
from lib.formal.lean_runner_types import (
    BV_CERT_MODULE,
    BvCertCheckResult,
    BvCertStatus,
    KERNEL_BRIDGE_NAMESPACE,
    LeanHarnessSpec,
    LeanInvocationRecord,
    ORACLE_HARNESS_MODULE,
    SPEC_CANDIDATE_MODULE,
)

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)


@dataclass(frozen=True)
class LeanStageContext:
    """Immutable shared context passed to all three `LeanRunner` stages."""

    runner: ProcessRunner
    lean_bin: str
    scratch_dir: Path
    display_path: str
    env: Mapping[str, str]
    lean_path_val: str


def _invoke_stage(
    ctx: LeanStageContext,
    *,
    stage: str,
    cmd: list[str],
    timeout_sec: float,
) -> tuple[ProcessResult, LeanInvocationRecord, tuple[str, ...], tuple[str,
                                                                       ...]]:
    """Executes one isolated `lean` command with PGID reaping and logs."""
    proc = ctx.runner.run(cmd,
                          cwd=ctx.scratch_dir,
                          env=ctx.env,
                          timeout_sec=timeout_sec,
                          check=False,
                          kill_process_group=True)
    errs, warns = extract_lean_diagnostics(proc.stdout, proc.stderr)
    rec = LeanInvocationRecord(stage, tuple(cmd), proc.returncode,
                               proc.timed_out, proc.duration_sec, proc.stdout,
                               proc.stderr, ctx.lean_path_val, errs)
    return proc, rec, errs, warns


def _raise_stage_timeout(
    ctx: LeanStageContext,
    proc: ProcessResult,
    *,
    stage: str,
    timeout_sec: float,
    label: str,
    remediation: str,
    extra_details: Mapping[str, object] | None = None,
) -> None:
    details: dict[str, object] = {
        "stage": stage,
        "spec_path": ctx.display_path,
        "timeout_sec": timeout_sec,
        "returncode": proc.returncode,
        "stderr": clip_diagnostic_text(proc.stderr),
    }
    if extra_details:
        details.update(extra_details)
    raise FormalGateError(
        f"{label} for `{ctx.display_path}` timed out after "
        f"{timeout_sec:.1f}s (process group terminated).",
        remediation=remediation,
        details=details)


def _raise_stage_failure(
    ctx: LeanStageContext,
    proc: ProcessResult,
    errs: tuple[str, ...],
    *,
    stage: str,
    label: str,
    remediation: str,
) -> None:
    preview = format_diagnostic_preview(errs, proc.stdout, proc.stderr)
    suffix = f" ({preview})" if preview else ""
    raise FormalGateError(
        f"{label} `{ctx.display_path}` (rc={proc.returncode}){suffix}.",
        remediation=remediation,
        details={
            "stage": stage,
            "spec_path": ctx.display_path,
            "returncode": proc.returncode,
            "error_lines": list(errs),
            "stdout": clip_diagnostic_text(proc.stdout),
            "stderr": clip_diagnostic_text(proc.stderr),
        })


def _is_nonempty_file(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def run_compile_stage(
    ctx: LeanStageContext,
    *,
    spec_source: str,
    timeout_sec: float,
    max_heartbeats: int,
    extra_args: Sequence[str],
    require_olean_output: bool,
) -> LeanInvocationRecord:
    """Compiles read-only `SpecCandidate.lean` to `SpecCandidate.olean`."""
    spec_file = stage_lean_file(ctx.scratch_dir,
                                f"{SPEC_CANDIDATE_MODULE}.lean",
                                spec_source,
                                read_only=True)
    olean_file = ctx.scratch_dir / f"{SPEC_CANDIDATE_MODULE}.olean"
    cmd = build_compile_command(lean_bin=ctx.lean_bin,
                                scratch_dir=ctx.scratch_dir,
                                spec_file=spec_file,
                                olean_file=olean_file,
                                max_heartbeats=max_heartbeats,
                                extra_args=extra_args)
    proc, rec, errs, warns = _invoke_stage(ctx,
                                           stage="compile_spec",
                                           cmd=cmd,
                                           timeout_sec=timeout_sec)
    if proc.timed_out:
        _raise_stage_timeout(
            ctx,
            proc,
            stage="compile_spec",
            timeout_sec=timeout_sec,
            label="Lean compilation",
            remediation="Simplify proof tactics or increase `timeout_sec`.")
    if proc.returncode != 0:
        _raise_stage_failure(
            ctx,
            proc,
            errs,
            stage="compile_spec",
            label="Lean failed to compile",
            remediation="Fix the reported Lean syntax/type/proof error(s) "
            "and rerun verification.")
    if errs or warns:
        joined = format_diagnostic_preview((*errs, *warns), proc.stdout,
                                           proc.stderr)
        raise FormalGateError(
            f"Lean compilation of `{ctx.display_path}` emitted warning/error "
            f"diagnostics despite exit 0: {joined}.",
            remediation="Resolve all warnings (including `sorry`) so "
            "`-DwarningAsError=true` passes cleanly.",
            details={
                "stage": "compile_spec",
                "spec_path": ctx.display_path,
                "error_lines": list(errs),
                "warning_lines": list(warns),
            })
    if require_olean_output and not _is_nonempty_file(olean_file):
        raise FormalGateError(
            f"Lean exited 0 compiling `{ctx.display_path}` but did not emit a "
            f"non-empty `{SPEC_CANDIDATE_MODULE}.olean` artifact.",
            remediation="Verify `lean_bin` points to the real Lean 4 compiler "
            "and the scratch directory is writable.",
            details={
                "stage": "compile_spec",
                "spec_path": ctx.display_path,
                "expected_artifact": f"{SPEC_CANDIDATE_MODULE}.olean",
            })
    return rec


def run_harness_stage(
    ctx: LeanStageContext,
    *,
    harness: LeanHarnessSpec,
    timeout_sec: float,
    max_heartbeats: int,
    extra_args: Sequence[str],
    require_olean_output: bool = False,
) -> tuple[LeanInvocationRecord, ParsedHarnessOutput, bool]:
    """Executes `_OracleHarness.lean` and parses `#print` / axiom streams."""
    h_file = stage_lean_file(ctx.scratch_dir, f"{harness.module_name}.lean",
                             harness.source_text)
    h_olean = (ctx.scratch_dir / f"{harness.module_name}.olean"
               if harness.uses_bv_decide else None)
    cmd = build_harness_command(lean_bin=ctx.lean_bin,
                                scratch_dir=ctx.scratch_dir,
                                harness_file=h_file,
                                olean_file=h_olean,
                                max_heartbeats=max_heartbeats,
                                extra_args=extra_args)
    proc, rec, errs, warns = _invoke_stage(ctx,
                                           stage="oracle_harness",
                                           cmd=cmd,
                                           timeout_sec=timeout_sec)
    if proc.timed_out:
        _raise_stage_timeout(
            ctx,
            proc,
            stage="oracle_harness",
            timeout_sec=timeout_sec,
            label="Lean oracle harness",
            remediation="Simplify sensitivity/cardinality tactics or increase "
            "`timeout_sec`.")
    if proc.returncode != 0:
        _raise_stage_failure(
            ctx,
            proc,
            errs,
            stage="oracle_harness",
            label="Lean oracle harness failed for",
            remediation="Ensure theorem, witness, counterexample, "
            "sensitivity, and cardinality declarations typecheck inside "
            f"`{KERNEL_BRIDGE_NAMESPACE}`.")
    parsed = parse_harness_stdout(proc.stdout, proc.stderr)
    if errs or parsed.error_lines or parsed.warning_lines or warns:
        all_d = (*errs, *parsed.error_lines, *parsed.warning_lines, *warns)
        preview = format_diagnostic_preview(all_d, proc.stdout, proc.stderr)
        raise FormalGateError(
            f"Lean oracle harness emitted warning/error diagnostics for "
            f"`{ctx.display_path}`: {preview}.",
            remediation="Resolve warnings (`sorry` or `linter.defProp`) "
            "before rerunning.",
            details={
                "stage":
                    "oracle_harness",
                "spec_path":
                    ctx.display_path,
                "error_lines":
                    list(dict.fromkeys((*errs, *parsed.error_lines))),
                "warning_lines":
                    list(dict.fromkeys((*warns, *parsed.warning_lines))),
            })
    if parsed.unparsed_lines:
        raise FormalGateError(
            f"Unexpected non-`#print` stdout emitted by Lean oracle harness: "
            f"{parsed.unparsed_lines[0]!r}.",
            remediation="Remove stray stdout (`#eval`/`#check`) and rerun.",
            details={
                "stage": "oracle_harness",
                "unparsed_lines": list(parsed.unparsed_lines),
            })
    has_h_olean = h_olean is not None and _is_nonempty_file(h_olean)
    if h_olean is not None and require_olean_output and not has_h_olean:
        raise FormalGateError(
            f"Lean exited 0 executing `{harness.module_name}.lean` with "
            "`bv_decide` witnesses, but did not emit a non-empty "
            f"`{harness.module_name}.olean` artifact.",
            remediation="Verify `lean_bin` writes `-o` artifacts before "
            "running `_BvCertEnvCheck.lean`.",
            details={
                "stage": "oracle_harness",
                "spec_path": ctx.display_path,
                "expected_artifact": f"{harness.module_name}.olean",
            })
    return rec, parsed, has_h_olean


def run_bv_cert_stage(
    ctx: LeanStageContext,
    *,
    bv_axioms: tuple[str, ...],
    target_theorems: Sequence[str],
    include_harness_module: bool,
    timeout_sec: float,
    max_heartbeats: int,
    max_rec_depth: int,
) -> BvCertCheckResult:
    """Runs synthesized `_BvCertEnvCheck.lean` when `bv_axioms` is non-empty."""
    if not bv_axioms:
        return BvCertCheckResult(status=BvCertStatus.NOT_REQUIRED)
    mods = [SPEC_CANDIDATE_MODULE]
    if include_harness_module:
        mods.append(ORACLE_HARNESS_MODULE)
    src = build_bv_cert_check_source(bv_axioms,
                                     import_modules=mods,
                                     target_theorem_names=target_theorems,
                                     max_heartbeats=max_heartbeats,
                                     max_rec_depth=max_rec_depth)
    cert_file = stage_lean_file(ctx.scratch_dir, f"{BV_CERT_MODULE}.lean", src)
    cmd = build_bv_cert_command(lean_bin=ctx.lean_bin,
                                scratch_dir=ctx.scratch_dir,
                                cert_file=cert_file,
                                max_heartbeats=max_heartbeats)
    proc, inv, _, _ = _invoke_stage(ctx,
                                    stage="bv_cert_env_check",
                                    cmd=cmd,
                                    timeout_sec=timeout_sec)
    if proc.timed_out:
        _raise_stage_timeout(
            ctx,
            proc,
            stage="bv_cert_env_check",
            timeout_sec=timeout_sec,
            label="Lean `_BvCertEnvCheck`",
            remediation="Increase `bv_cert_timeout_sec` or split the wide "
            "bitvector proof.",
            extra_details={"checked_axioms": list(bv_axioms)})
    res = parse_bv_cert_output(proc.stdout,
                               proc.stderr,
                               expected_axioms=bv_axioms,
                               returncode=proc.returncode,
                               timed_out=proc.timed_out,
                               invocation=inv,
                               source_script=src)
    if res.status == BvCertStatus.FAILED:
        reasons = [
            f"{o.axiom_name}: {o.detail}" for o in res.outcomes
            if o.status == BvCertStatus.FAILED
        ]
        raise FormalGateError(
            f"`bv_decide` certificate verification failed for "
            f"`{ctx.display_path}`: {'; '.join(reasons[:4])}.",
            remediation="Remove unverified/forged `bv_decide` axiom(s) or "
            "`unsafe`/`partial`/`opaque` constants in the proof term.",
            details={
                "stage": "bv_cert_env_check",
                "spec_path": ctx.display_path,
                "returncode": proc.returncode,
                "failed_axioms": list(res.failed_axioms),
                "stdout": clip_diagnostic_text(proc.stdout),
                "stderr": clip_diagnostic_text(proc.stderr),
            })
    return res
