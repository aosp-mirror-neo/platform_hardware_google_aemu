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
"""Pure zero-I/O JSON/mapping parser for `SpecialistFileProposal`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import fields as dataclass_fields
from typing import Any, Final, TypeVar

from lib.formal.anchor_primitives import (
    normalize_relative_path,
    require_bool,
    require_str,
)
from lib.formal.anchor_types import ApprovedHunkExemption, SymbolAnchor
from lib.formal.gate_v2_artifact_types import (
    LeanProofArtifact,
    SmtProofArtifact,
    SolverDispatchResult,
    TlcProofArtifact,
)
from lib.formal.gate_v2_coordinator_types import SpecialistFileProposal
from lib.formal.receipt_anchor_codec import (
    approved_exemption_from_dict,
    symbol_anchor_from_dict,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)

_T = TypeVar("_T")


def _opt_str(raw: Mapping[str, Any], key: str) -> str:
    val = raw.get(key)
    return "" if val is None else require_str(val, label=key)


def _seq_field(raw: Mapping[str, Any], key: str) -> Sequence[Any]:
    val = raw.get(key)
    if val is None:
        return ()
    if isinstance(
            val,
        (str, bytes, bytearray, Mapping)) or not isinstance(val, Sequence):
        raise ValueError(f"Invalid {key}: expected list/tuple.")
    return val


def _raise_entry_err(label: str, item: object) -> Any:
    raise ValueError(f"Invalid {label} entry type: {type(item).__name__}.")


def _build_nested_dataclass(
    raw_val: object,
    cls: type[_T],
    *,
    label: str,
) -> _T | None:
    """Validates mapping keys and normalizes `TypeError` to `ValueError`."""
    if raw_val is None:
        return None
    if isinstance(raw_val, cls):
        return raw_val
    if not isinstance(raw_val, Mapping):
        raise ValueError(
            f"Invalid {label}: expected {cls.__name__} or mapping, got "
            f"{type(raw_val).__name__}.")
    allowed = {f.name for f in dataclass_fields(cls)}  # type: ignore[arg-type]
    non_str = [k for k in raw_val if not isinstance(k, str)]
    if non_str:
        raise ValueError(
            f"Invalid {label}: non-string field key(s) {non_str!r}.")
    unknown = sorted(set(raw_val.keys()) - allowed)
    if unknown:
        raise ValueError(
            f"Invalid {label}: unexpected field key(s) {unknown!r}.")
    try:
        return cls(**dict(raw_val))
    except TypeError as exc:
        raise ValueError(f"Invalid {label} fields: {exc}") from exc


def _validate_untrusted_artifacts(
    *,
    tlc_art: TlcProofArtifact | None,
    lean_art: LeanProofArtifact | None,
    pre_res: SolverDispatchResult | None,
    exemptions: tuple[ApprovedHunkExemption, ...] = (),
    allow_pre_verified: bool,
) -> None:
    """Enforces soundness guards on untrusted Stage-1 specialist proposals."""
    if not allow_pre_verified:
        if pre_res is not None:
            raise ValueError("Untrusted specialist proposal cannot supply "
                             "pre_verified_solver_result in live B3 mode.")
        if any(ex.stage2_verified for ex in exemptions):
            raise ValueError("Untrusted specialist proposal cannot supply "
                             "stage2_verified=True exemptions in live B3 mode.")
    if lean_art is not None and lean_art.skip_syntax_precheck:
        raise ValueError("Untrusted specialist proposal cannot set "
                         "LeanProofArtifact.skip_syntax_precheck=True.")
    if tlc_art is not None:
        if not tlc_art.enforce_env_parity:
            raise ValueError("Untrusted specialist proposal cannot set "
                             "TlcProofArtifact.enforce_env_parity=False.")
        if tlc_art.allow_init_diff:
            raise ValueError("Untrusted specialist proposal cannot set "
                             "TlcProofArtifact.allow_init_diff=True.")
        if tlc_art.allow_deadlock:
            raise ValueError("Untrusted specialist proposal cannot set "
                             "TlcProofArtifact.allow_deadlock=True.")
        if tlc_art.allowed_differing_ops:
            raise ValueError(
                "Untrusted specialist proposal cannot set non-empty "
                "TlcProofArtifact.allowed_differing_ops.")


def _validate_artifact_matches_claim(prop: SpecialistFileProposal) -> None:
    """Rejects anchored proofs whose artifact contradicts the claimed proof.

    Without this, a solver verdict for one artifact (for example a Lean
    equivalence proof) could be stamped onto a different `proof_mode`.
    """
    if prop.kind != "anchored_proof":
        return
    mismatch = prop.proof_artifact_mismatch
    if mismatch:
        raise ValueError(
            f"Specialist proposal for {prop.file_path!r} {mismatch}")


def _parse_anchor_item(item: object) -> SymbolAnchor:
    if isinstance(item, SymbolAnchor):
        return item
    if not isinstance(item, Mapping):
        return _raise_entry_err("anchor", item)
    try:
        return symbol_anchor_from_dict(item)
    except TypeError as exc:
        raise ValueError(f"Invalid anchor entry: {exc}") from exc


def _parse_exemption_item(item: object) -> ApprovedHunkExemption:
    if isinstance(item, ApprovedHunkExemption):
        return item
    if not isinstance(item, Mapping):
        return _raise_entry_err("exemption", item)
    try:
        return approved_exemption_from_dict(item)
    except TypeError as exc:
        raise ValueError(f"Invalid exemption entry: {exc}") from exc


def parse_specialist_proposal(
    raw: object,
    *,
    expected_file_path: str,
    allow_pre_verified: bool = False,
) -> SpecialistFileProposal:
    """Normalizes a `SpecialistFileProposal` or strict JSON mapping payload."""
    target = normalize_relative_path(expected_file_path, label="file_path")
    allow_pre = require_bool(allow_pre_verified, label="allow_pre_verified")
    if isinstance(raw, SpecialistFileProposal):
        if raw.file_path != target:
            raise ValueError(
                f"Specialist proposal targets {raw.file_path!r}, expected "
                f"{target!r}.")
        _validate_untrusted_artifacts(
            tlc_art=raw.tlc_artifact,
            lean_art=raw.lean_artifact,
            pre_res=raw.pre_verified_solver_result,
            exemptions=raw.exemptions,
            allow_pre_verified=allow_pre,
        )
        _validate_artifact_matches_claim(raw)
        return raw
    if not isinstance(raw, Mapping):
        raise ValueError(
            f"Specialist runner returned {type(raw).__name__}; expected "
            "SpecialistFileProposal or mapping.")
    raw_fp = raw.get("file_path")
    fp = (target if raw_fp is None else normalize_relative_path(
        require_str(raw_fp, label="file_path"), label="file_path"))
    if fp != target:
        raise ValueError(
            f"Specialist proposal targets {fp!r}, expected {target!r}.")
    if "kind" not in raw or "proof_mode" not in raw:
        raise ValueError(
            "Specialist proposal requires 'kind' and 'proof_mode' fields.")
    anchors = tuple(
        _parse_anchor_item(item) for item in _seq_field(raw, "anchors"))
    exemptions = tuple(
        _parse_exemption_item(item) for item in _seq_field(raw, "exemptions"))
    tlc_art = _build_nested_dataclass(raw.get("tlc_artifact"),
                                      TlcProofArtifact,
                                      label="tlc_artifact")
    smt_art = _build_nested_dataclass(raw.get("smt_artifact"),
                                      SmtProofArtifact,
                                      label="smt_artifact")
    lean_art = _build_nested_dataclass(raw.get("lean_artifact"),
                                       LeanProofArtifact,
                                       label="lean_artifact")
    pre_res = _build_nested_dataclass(raw.get("pre_verified_solver_result"),
                                      SolverDispatchResult,
                                      label="pre_verified_solver_result")
    _validate_untrusted_artifacts(
        tlc_art=tlc_art,
        lean_art=lean_art,
        pre_res=pre_res,
        exemptions=exemptions,
        allow_pre_verified=allow_pre,
    )
    raw_findings = _seq_field(raw, "blocking_findings")
    proposal = SpecialistFileProposal(
        file_path=target,
        kind=raw["kind"],
        proof_mode=raw["proof_mode"],
        engine=raw.get("engine", "none"),
        old_path=raw.get("old_path"),
        is_file_deletion=require_bool(raw.get("is_file_deletion", False),
                                      label="is_file_deletion"),
        anchors=anchors,
        exemptions=exemptions,
        is_constant_state_reset=require_bool(raw.get("is_constant_state_reset",
                                                     False),
                                             label="is_constant_state_reset"),
        has_domain_restriction=require_bool(raw.get("has_domain_restriction",
                                                    False),
                                            label="has_domain_restriction"),
        boundary_reason=_opt_str(raw, "boundary_reason"),
        exemption_reason=_opt_str(raw, "exemption_reason"),
        counterexample_summary=_opt_str(raw, "counterexample_summary"),
        tlc_artifact=tlc_art,
        smt_artifact=smt_art,
        lean_artifact=lean_art,
        pre_verified_solver_result=pre_res,
        blocking_findings=tuple(
            require_str(x, label="blocking_findings") for x in raw_findings),
        notes=_opt_str(raw, "notes"),
    )
    _validate_artifact_matches_claim(proposal)
    return proposal


__all__ = ["parse_specialist_proposal"]
