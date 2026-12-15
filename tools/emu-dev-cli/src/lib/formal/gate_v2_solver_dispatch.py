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
"""Bounded PGID-safe TLC adapter and unified proof artifact dispatcher."""

from __future__ import annotations

from pathlib import Path
import tempfile
import time
from typing import Final

from lib.formal.anchor_primitives import FormalGateError, require_bool
from lib.formal.gate_v2_artifact_types import (
    SolverDispatchResult,
    SolverTimeoutPolicy,
    TlcProofArtifact,
)
from lib.formal.gate_v2_coordinator_primitives import (
    DEFAULT_SOLVER_TIMEOUT_SEC,
    validate_positive_timeout,
)
from lib.formal.gate_v2_coordinator_types import SpecialistFileProposal
from lib.formal.gate_v2_lean_dispatch import dispatch_lean_proof
from lib.formal.gate_v2_smt_dispatch import dispatch_smt_proof
from lib.formal.gate_v2_solver_protocols import (
    LeanSolverProtocol,
    SECURITY_SOLVER_CODES,
    SmtSolverProtocol,
    TlcSolverProtocol,
    is_timeout_error,
)
from lib.formal.receipt_primitives import FormalEngine
from lib.formal.smt_runner import STATUS_COUNTEREXAMPLE, SmtRunner
from lib.formal.tlc_runner import TlcRunner

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)

_TLC_COUNTEREXAMPLE_TOKENS: Final[tuple[str, ...]] = (
    "violated",
    "counterexample",
    "deadlock",
    "assertion",
    "temporal property",
)
_TLC_VIOLATION_KINDS: Final[frozenset[str]] = frozenset({
    "invariant",
    "invariant_init",
    "deadlock",
    "action_property",
    "temporal_property",
    "assert",
})


def _is_tlc_counterexample_error(exc: FormalGateError) -> bool:
    details = exc.details or {}
    if "violated_kind" in details:
        vkind = details["violated_kind"]
        if vkind is None:
            return False
        return str(vkind).lower() in _TLC_VIOLATION_KINDS
    if str(details.get("status", "")).lower() == STATUS_COUNTEREXAMPLE:
        return True
    if "returncode" in details:
        return False
    msg = (exc.message or "").lower()
    return "fixed" in msg and any(t in msg for t in _TLC_COUNTEREXAMPLE_TOKENS)


def _safe_stage_root(scratch_dir: Path | str | None) -> str | None:
    if scratch_dir is None:
        return None
    root = Path(scratch_dir)
    if root.is_symlink():
        raise FormalGateError(
            f"Refusing symlinked solver scratch directory: {root}",
            error_code="SCRATCH_SYMLINK_REJECTED",
            remediation="Configure a real non-symlink scratch directory.",
        )
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


def _write_staged_text(base_dir: Path, filename: str, content: str) -> Path:
    if ("/" in filename or "\\" in filename or ".." in filename
            or "\x00" in filename or not filename.strip()):
        raise FormalGateError(
            f"Unsafe staged solver filename: {filename!r}.",
            error_code="INVALID_SOLVER_ARTIFACT_NAME",
            remediation="Use bare filenames without path separators.",
        )
    dest = base_dir / filename
    try:
        # Pin LF so staged specs are byte-identical on every host platform.
        dest.write_text(content, encoding="utf-8", newline="\n")
    except OSError as exc:
        # Omit the untrusted, possibly huge filename; `cause` retains it.
        raise FormalGateError(
            f"Failed staging solver artifact: {exc.strerror or exc}",
            error_code="SOLVER_ARTIFACT_STAGING_FAILED",
            remediation="Ensure the scratch directory is writable and the "
            "module name fits the filesystem filename limit.",
            cause=exc,
        ) from exc
    return dest


def _stage_tlc_artifact(
    root: Path,
    artifact: TlcProofArtifact,
) -> tuple[Path, Path, Path, Path]:
    """Writes `Buggy`/`Fixed` specs, configs, and helper modules to `root`."""
    b_tla = _write_staged_text(root, f"{artifact.buggy_module_name}.tla",
                               artifact.buggy_tla_source)
    b_cfg = _write_staged_text(root, f"{artifact.buggy_module_name}.cfg",
                               artifact.buggy_cfg_source)
    f_tla = _write_staged_text(root, f"{artifact.fixed_module_name}.tla",
                               artifact.fixed_tla_source)
    f_cfg = _write_staged_text(root, f"{artifact.fixed_module_name}.cfg",
                               artifact.fixed_cfg_source)
    for mod_name, mod_src in artifact.module_sources.items():
        fname = mod_name if mod_name.endswith(".tla") else f"{mod_name}.tla"
        _write_staged_text(root, fname, mod_src)
    return b_tla, b_cfg, f_tla, f_cfg


def _tlc_error_to_result(
    exc: FormalGateError,
    limit: float,
    elapsed: float,
) -> SolverDispatchResult:
    if exc.error_code in SECURITY_SOLVER_CODES:
        raise exc
    if is_timeout_error(exc):
        return SolverDispatchResult(
            engine="tlc",
            status="inconclusive_boundary",
            passed=False,
            timed_out=True,
            duration_sec=elapsed,
            reason=f"TLC timed out after {limit:.1f}s: {exc.message}",
        )
    if _is_tlc_counterexample_error(exc):
        return SolverDispatchResult(
            engine="tlc",
            status="failed_counterexample",
            passed=False,
            duration_sec=elapsed,
            reason=exc.message,
            counterexample_summary=exc.message,
        )
    return SolverDispatchResult(
        engine="tlc",
        status="rejected",
        passed=False,
        duration_sec=elapsed,
        reason=exc.message,
    )


def _check_tlc_soundness_policy(
    artifact: TlcProofArtifact,
    *,
    allow_soundness_overrides: bool,
) -> SolverDispatchResult | None:
    if allow_soundness_overrides:
        return None
    reasons: list[str] = []
    if not artifact.enforce_env_parity:
        reasons.append("enforce_env_parity=False")
    if artifact.allow_init_diff:
        reasons.append("allow_init_diff=True")
    if artifact.allow_deadlock:
        reasons.append("allow_deadlock=True")
    if artifact.allowed_differing_ops:
        reasons.append("non-empty allowed_differing_ops")
    if not reasons:
        return None
    return SolverDispatchResult(
        engine="tlc",
        status="rejected",
        passed=False,
        reason="TLC differential soundness guard(s) disallowed without "
        f"explicit trusted policy override: {', '.join(reasons)}.",
    )


def dispatch_tlc_proof(
    tlc_runner: TlcRunner | TlcSolverProtocol | None,
    artifact: TlcProofArtifact,
    *,
    timeout_sec: float = DEFAULT_SOLVER_TIMEOUT_SEC,
    scratch_dir: Path | str | None = None,
    allow_soundness_overrides: bool = False,
) -> SolverDispatchResult:
    """Stages TLC differential files in scratch dir and runs `TlcRunner`."""
    limit = validate_positive_timeout(timeout_sec, label="timeout_sec")
    allow_ovr = require_bool(allow_soundness_overrides,
                             label="allow_soundness_overrides")
    policy_err = _check_tlc_soundness_policy(
        artifact, allow_soundness_overrides=allow_ovr)
    if policy_err is not None:
        return policy_err
    if tlc_runner is None:
        return SolverDispatchResult(
            engine="tlc",
            status="inconclusive_boundary",
            passed=False,
            reason="TlcRunner is not configured for differential check.",
        )
    if isinstance(tlc_runner, TlcSolverProtocol):
        t0 = time.monotonic()
        try:
            return tlc_runner.verify_tlc(
                artifact,
                timeout_sec=limit,
                scratch_dir=None if scratch_dir is None else str(scratch_dir),
            )
        except FormalGateError as exc:
            return _tlc_error_to_result(exc, limit,
                                        max(0.0,
                                            time.monotonic() - t0))
    stage_parent = _safe_stage_root(scratch_dir)
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="gate_v2_tlc_",
                                     dir=stage_parent) as tmp:
        root = Path(tmp)
        try:
            b_tla, b_cfg, f_tla, f_cfg = _stage_tlc_artifact(root, artifact)
            diff_res = tlc_runner.run_differential(
                buggy_tla=b_tla,
                buggy_cfg=b_cfg,
                fixed_tla=f_tla,
                fixed_cfg=f_cfg,
                target=artifact.target,
                expect_deadlock=artifact.expect_deadlock,
                allow_deadlock=(artifact.allow_deadlock
                                if allow_ovr else False),
                module_search_paths=(root, ),
                timeout_sec=limit,
                enforce_env_parity=(artifact.enforce_env_parity
                                    if allow_ovr else True),
                allow_init_diff=(artifact.allow_init_diff
                                 if allow_ovr else False),
                allowed_differing_ops=(artifact.allowed_differing_ops
                                       if allow_ovr else ()),
            )
        except FormalGateError as exc:
            return _tlc_error_to_result(exc, limit,
                                        max(0.0,
                                            time.monotonic() - t0))
    elapsed = max(0.0, time.monotonic() - t0)
    if diff_res.passed:
        return SolverDispatchResult(
            engine="tlc",
            status="verified",
            passed=True,
            duration_sec=elapsed,
            reason="TLC differential check verified Buggy violation and "
            "Fixed safety.",
            metadata={
                "target": diff_res.target or "",
                "companion_ran": diff_res.coverage_check.companion_ran,
            },
        )
    return SolverDispatchResult(
        engine="tlc",
        status="failed_counterexample",
        passed=False,
        duration_sec=elapsed,
        reason="TLC differential check did not pass.",
        counterexample_summary=f"target={diff_res.target!r}",
    )


def _reject_proposal(
    proposal: SpecialistFileProposal,
    reason: str,
    *,
    preferred_engine: FormalEngine = "none",
) -> SolverDispatchResult:
    """Builds the `rejected` verdict for a proposal no solver may check."""
    engine = preferred_engine
    if engine == "none":
        engine = proposal.engine
    if engine == "none":
        engine = "smt"
    return SolverDispatchResult(
        engine=engine,
        status="rejected",
        passed=False,
        is_constant_state_reset=proposal.is_constant_state_reset,
        has_domain_restriction=proposal.has_domain_restriction,
        reason=reason,
    )


def dispatch_proof_artifact(
    proposal: SpecialistFileProposal,
    *,
    tlc_runner: TlcRunner | TlcSolverProtocol | None = None,
    smt_runner: SmtRunner | SmtSolverProtocol | None = None,
    lean_solver: LeanSolverProtocol | None = None,
    timeouts: SolverTimeoutPolicy | None = None,
    scratch_dir: Path | str | None = None,
    allow_pre_verified: bool = False,
) -> SolverDispatchResult:
    """Dispatches a `SpecialistFileProposal`'s proof artifact to its engine."""
    policy = timeouts or SolverTimeoutPolicy()
    allow_pre = require_bool(allow_pre_verified, label="allow_pre_verified")
    mismatch = proposal.proof_artifact_mismatch
    if mismatch:
        return _reject_proposal(
            proposal, f"Proposal for {proposal.file_path!r} {mismatch}")
    pre_verified = proposal.pre_verified_solver_result
    if pre_verified is not None and allow_pre:
        return pre_verified
    if pre_verified is not None:
        return _reject_proposal(
            proposal,
            f"Proposal for {proposal.file_path!r} supplied untrusted "
            "pre_verified_solver_result while allow_pre_verified=False.",
            preferred_engine=pre_verified.engine,
        )
    if proposal.tlc_artifact is not None:
        return dispatch_tlc_proof(
            tlc_runner,
            proposal.tlc_artifact,
            timeout_sec=policy.tlc_timeout_sec,
            scratch_dir=scratch_dir,
        )
    if proposal.smt_artifact is not None:
        return dispatch_smt_proof(
            smt_runner,
            proposal.smt_artifact,
            timeout_sec=policy.z3_timeout_sec,
        )
    if proposal.lean_artifact is not None:
        return dispatch_lean_proof(
            lean_solver,
            proposal.lean_artifact,
            timeout_sec=policy.lean_timeout_sec,
            scratch_dir=scratch_dir,
        )
    return _reject_proposal(
        proposal,
        f"Proposal for {proposal.file_path!r} claimed anchored_proof "
        "without supplying a TLC, SMT, or Lean artifact.",
    )


__all__ = [
    "dispatch_lean_proof",
    "dispatch_proof_artifact",
    "dispatch_smt_proof",
    "dispatch_tlc_proof",
]
