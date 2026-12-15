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
"""Per-file `B1` authoring receipt probe and live provenance validation."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Final

from lib.commit_provider_types import CommitFileProvider
from lib.formal.anchor_primitives import FormalGateError
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.gate_v2_solver_protocols import (
    B1LookupResult,
    B1ProbeOptions,
)
from lib.formal.receipt_b1_b2 import compute_authoring_file_provenance
from lib.formal.receipt_cache_io import load_authoring_receipt
from lib.formal.receipt_primitives import FormalEngine, normalize_git_oid
from lib.formal.receipt_provenance_types import AuthoringFileProvenance
from lib.formal.receipt_validator import ReceiptSoundnessValidator
from lib.formal.state_surface_types import StateSurfaceFileDecision

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)

# Check unrestricted proofs across all engines before scoped variants.
_FLAG_COMBINATIONS: Final[tuple[tuple[bool, bool], ...]] = (
    (False, False),
    (False, True),
    (True, False),
    (True, True),
)

_SECURITY_ERROR_CODES: Final[frozenset[str]] = frozenset({
    "RECEIPT_SYMLINK_REJECTED",
    "RECEIPT_PATH_ESCAPE",
})


def _candidate_provenances(
    base: AuthoringFileProvenance,
    engines: Sequence[FormalEngine],
) -> Iterator[AuthoringFileProvenance]:
    """Yields cache keys in promotion order: every engine per flag pair."""
    for is_reset, has_dom in _FLAG_COMBINATIONS:
        for engine in engines:
            yield replace(
                base,
                engine=engine,
                is_constant_state_reset=is_reset,
                has_domain_restriction=has_dom,
            )


def _probe_candidate(
    formal_cache_root: Path,
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
    file_decision: StateSurfaceFileDecision,
    prov: AuthoringFileProvenance,
    *,
    diff_span: FileDiffLineSpans | None,
    opts: B1ProbeOptions,
    validator: ReceiptSoundnessValidator,
    reject_reasons: list[str],
) -> B1LookupResult | None:
    """Returns a `B1` hit for the receipt cached under `prov`, else None.

    Appends to `reject_reasons` when a cached receipt exists but is unreadable,
    ineligible for promotion, or fails live validation.
    """
    engine = prov.engine
    scope = (f"{engine}({prov.is_constant_state_reset},"
             f"{prov.has_domain_restriction})")
    try:
        loaded = load_authoring_receipt(
            formal_cache_root,
            prov,
            max_bytes=opts.max_bytes,
            strict=True,
        )
    except FormalGateError as exc:
        if (opts.propagate_symlink_errors
                and exc.error_code in _SECURITY_ERROR_CODES):
            raise
        reject_reasons.append(f"{scope}: {exc.error_code}: {exc.message}")
        return None
    if loaded is None:
        return None
    if loaded.disposition.disposition_kind != "anchored_proof":
        reject_reasons.append(
            f"{engine}: cached disposition_kind="
            f"{loaded.disposition.disposition_kind!r} is ineligible "
            "for B1 promotion.")
        return None
    val_res = validator.validate_authoring_receipt(
        loaded,
        commit_provider=commit_file_provider,
        commit_sha=commit_sha,
        diff_span=diff_span,
        hunks=file_decision.stateful_hunks or None,
        allow_unaudited_scope_deferral=True,
    )
    if not val_res.valid:
        codes = ", ".join(i.code for i in val_res.issues)
        reject_reasons.append(f"{scope}: failed validation [{codes}].")
        return None
    audit_trusted = (opts.trust_cached_scope_audit
                     and loaded.stage2_scope_audit_verified)
    return B1LookupResult(
        file_path=file_decision.rel_path,
        hit=True,
        authoring_receipt=loaded,
        provenance=loaded.provenance,
        validation_result=val_res,
        requires_stage2_scope_audit=(loaded.requires_stage2_scope_audit
                                     and not audit_trusted),
        reject_reasons=tuple(reject_reasons),
    )


def resolve_b1_authoring_receipt(
    formal_cache_root: Path,
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
    file_decision: StateSurfaceFileDecision,
    *,
    diff_span: FileDiffLineSpans | None = None,
    options: B1ProbeOptions | None = None,
) -> B1LookupResult:
    """Probes `<formal_cache_root>/receipts/<provenance_sha256>_<engine>.json`.

    Candidates iterate `_FLAG_COMBINATIONS` as the outer loop and
    `options.engines` as the inner loop so unrestricted `(False, False)`
    receipts of any engine promote silently ahead of scoped receipts of
    earlier engines.
    """
    opts = options or B1ProbeOptions()
    clean_sha = normalize_git_oid(commit_sha, label="commit_sha")
    rel_path = file_decision.rel_path
    active_validator = opts.resolve_validator()
    if not opts.engines:
        return B1LookupResult(file_path=rel_path, hit=False)

    try:
        base_prov = compute_authoring_file_provenance(
            commit_file_provider,
            clean_sha,
            rel_path,
            engine=opts.engines[0],
            old_path=file_decision.old_path,
            is_constant_state_reset=False,
            has_domain_restriction=False,
            max_hops=opts.effective_max_hops,
            max_package_siblings=opts.effective_max_package_siblings,
            max_blob_bytes=opts.effective_max_blob_bytes,
        )
    except (FormalGateError, ValueError) as exc:
        return B1LookupResult(
            file_path=rel_path,
            hit=False,
            reject_reasons=(f"{opts.engines[0]}: provenance failed: {exc}", ),
        )

    reject_reasons: list[str] = []
    for prov in _candidate_provenances(base_prov, opts.engines):
        hit = _probe_candidate(
            formal_cache_root,
            commit_file_provider,
            clean_sha,
            file_decision,
            prov,
            diff_span=diff_span,
            opts=opts,
            validator=active_validator,
            reject_reasons=reject_reasons,
        )
        if hit is not None:
            return hit
    return B1LookupResult(
        file_path=rel_path,
        hit=False,
        reject_reasons=tuple(reject_reasons),
    )


def resolve_b1_batch(
    formal_cache_root: Path,
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
    file_decisions: Sequence[StateSurfaceFileDecision],
    *,
    diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
    options: B1ProbeOptions | None = None,
) -> dict[str, B1LookupResult]:
    """Resolves `B1` authoring cache entries for a sequence of decisions."""
    results: dict[str, B1LookupResult] = {}
    diff_map = diffs_by_file or {}
    for dec in file_decisions:
        if not dec.requires_formal_receipt:
            continue
        results[dec.rel_path] = resolve_b1_authoring_receipt(
            formal_cache_root,
            commit_file_provider,
            commit_sha,
            dec,
            diff_span=diff_map.get(dec.rel_path),
            options=options,
        )
    return results


__all__ = [
    "B1ProbeOptions",
    "resolve_b1_authoring_receipt",
    "resolve_b1_batch",
]
