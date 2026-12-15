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
"""`CommitFileProvider`-backed `B1` authoring receipt & boundary writers."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import sys
from typing import Any

from commands.formal.anchor_parse import (
    AuthoringReceiptOptions,
    load_anchor_bundle,
)
from commands.formal.common import (
    ProviderFactory,
    clean_path_str,
    default_formal_cache_dir,
    read_bounded_text_file,
    resolve_commit_ref,
    resolve_provider,
    run_git_diff_unified,
    utc_timestamp_iso,
)
from core.context import ExecutionContext
from core.errors import FormalGateError, UsageError
from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    WORKING_TREE_REF,
    git_blob_oid_bytes,
)
from lib.formal.anchors import (
    FileCoverageDisposition,
    FileDiffLineSpans,
    StateAnchorChecker,
    build_stateful_hunk_spans,
    normalize_relative_path,
    parse_unified_diff,
)
from lib.formal.receipt_store import (
    AuthoringFileProvenance,
    AuthoringFileReceipt,
    DELETED_BLOB_SENTINEL,
    FormalEngine,
    MIN_BOUNDARY_REASON_LEN,
    atomic_write_utf8_no_symlink,
    authoring_provenance_to_dict,
    compute_authoring_file_provenance,
    save_authoring_receipt,
)

_DARWIN_SYSTEM_SYMLINKS: frozenset[Path] = frozenset(
    {Path("/tmp"), Path("/var"), Path("/etc")})

__all__ = (
    "AuthoringReceiptOptions",
    "compute_provenance_for_target",
    "write_authoring_proof_receipt",
    "write_boundary_receipt",
    "write_verdict_json_file",
)


def _compute_worktree_provenance(
    provider: CommitFileProvider,
    norm_rel: str,
    *,
    engine: FormalEngine,
    norm_old: str | None,
    is_constant_state_reset: bool,
    has_domain_restriction: bool,
) -> AuthoringFileProvenance:
    lookup_old = norm_old if norm_old is not None else norm_rel
    try:
        pair = provider.read_file_pair(WORKING_TREE_REF,
                                       old_path=lookup_old,
                                       new_path=norm_rel)
        dep_digest = provider.dependency_tree_digest(WORKING_TREE_REF,
                                                     (norm_rel,))
    except CommitFileProviderError as exc:
        raise FormalGateError(
            f"Unable to compute working-tree provenance for {norm_rel!r}: {exc}",
            error_code="PROVENANCE_RESOLUTION_FAILED",
            remediation="Ensure the target path exists inside the worktree.",
            cause=exc,
        ) from exc
    obj_fmt = getattr(getattr(provider, "git_provider", None), "object_format",
                      "sha1")
    pre_oid = pair.pre_blob_oid
    if pre_oid is None and not pair.is_root_commit and pair.pre_text is not None:
        pre_oid = git_blob_oid_bytes(pair.pre_text.encode("utf-8"),
                                     object_format=obj_fmt)
    post_oid = pair.post_blob_oid
    if post_oid is None and pair.post_text is not None:
        post_oid = git_blob_oid_bytes(pair.post_text.encode("utf-8"),
                                      object_format=obj_fmt)
    if pre_oid is None and post_oid is None:
        raise FormalGateError(
            f"Path {norm_rel!r} does not exist in worktree or base ref.",
            error_code="FILE_ABSENT_IN_COMMIT",
            remediation="Verify the repo-relative `--target-file` path.",
        )
    return AuthoringFileProvenance(
        rel_path=norm_rel,
        pre_blob_sha=pre_oid,
        post_blob_sha_or_deleted=(DELETED_BLOB_SENTINEL
                                  if post_oid is None else post_oid),
        dependency_tree_digest=dep_digest,
        engine=engine,
        is_constant_state_reset=is_constant_state_reset,
        has_domain_restriction=has_domain_restriction,
        old_path=norm_old if norm_old != norm_rel else None,
    )


def compute_provenance_for_target(
    provider: CommitFileProvider,
    commit_ref: str,
    rel_path: str,
    *,
    engine: FormalEngine,
    old_path: str | None = None,
    is_constant_state_reset: bool = False,
    has_domain_restriction: bool = False,
) -> tuple[str, AuthoringFileProvenance]:
    """Resolves `commit_ref` and returns `(resolved_ref, provenance)`."""
    try:
        norm_rel = normalize_relative_path(rel_path, label="target_file")
        norm_old = (normalize_relative_path(old_path, label="old_path")
                    if old_path is not None and old_path.strip() else None)
    except ValueError as exc:
        raise UsageError(
            str(exc),
            remediation="Pass a normalized repo-relative POSIX path.",
            cause=exc,
        ) from exc
    resolved = resolve_commit_ref(provider, commit_ref)
    if resolved == WORKING_TREE_REF:
        return resolved, _compute_worktree_provenance(
            provider,
            norm_rel,
            engine=engine,
            norm_old=norm_old,
            is_constant_state_reset=is_constant_state_reset,
            has_domain_restriction=has_domain_restriction,
        )
    return resolved, compute_authoring_file_provenance(
        provider,
        resolved,
        norm_rel,
        engine=engine,
        old_path=norm_old,
        is_constant_state_reset=is_constant_state_reset,
        has_domain_restriction=has_domain_restriction,
    )


def _resolve_target_diff_span(
    ctx: ExecutionContext,
    options: AuthoringReceiptOptions,
    norm_rel: str,
    resolved_ref: str,
    *,
    old_path: str | None = None,
) -> FileDiffLineSpans | None:
    if options.diff_file is not None and options.diff_file.strip():
        _, text = read_bounded_text_file(options.diff_file, label="diff file")
        return parse_unified_diff(text).get(norm_rel)
    if options.auto_diff:
        rel_paths = (tuple(dict.fromkeys((old_path, norm_rel)))
                     if old_path else (norm_rel,))
        spans = run_git_diff_unified(
            options.repo_dir,
            ctx,
            commit_ref=resolved_ref,
            base_ref=options.base_ref,
            worktree=options.worktree,
            rel_paths=rel_paths,
        )
        return spans.get(norm_rel)
    return None


def _summarize_written_receipt(
    saved_path: Path,
    receipt: AuthoringFileReceipt,
    resolved_ref: str,
) -> dict[str, Any]:
    prov = receipt.provenance
    disp = receipt.disposition
    return {
        "receipt_path": str(saved_path),
        "cache_filename": receipt.cache_filename,
        "provenance_sha256": prov.provenance_sha256,
        "engine": prov.engine,
        "rel_path": prov.rel_path,
        "commit_ref": resolved_ref,
        "disposition_kind": disp.disposition_kind,
        "proof_mode": disp.proof_mode,
        "anchor_count": len(disp.anchors),
        "hunk_count": len(disp.stateful_hunks),
        "requires_stage2_scope_audit": receipt.requires_stage2_scope_audit,
        "eligible_for_silent_b1_promotion":
            receipt.eligible_for_silent_b1_promotion,
        "artifact_refs": list(receipt.artifact_refs),
        "created_at": receipt.created_at,
        "provenance": authoring_provenance_to_dict(prov),
    }


def _persist_authoring_receipt(
    ctx: ExecutionContext,
    *,
    engine: FormalEngine,
    options: AuthoringReceiptOptions,
    disposition_kind: str,
    proof_mode: str,
    boundary_reason: str = "",
    is_constant_state_reset: bool = False,
    has_domain_restriction: bool = False,
    verify_anchors: bool = False,
    metadata: Mapping[str, Any] | None = None,
    provider_factory: ProviderFactory | None = None,
) -> dict[str, Any]:
    if not options.target_file or not options.target_file.strip():
        raise UsageError(
            "--target-file is required when writing an authoring receipt.",
            remediation="Pass `--target-file <repo-relative-path>`.",
        )
    provider = resolve_provider(
        options.repo_dir,
        ctx,
        worktree=options.worktree,
        base_ref=options.base_ref,
        provider_factory=provider_factory,
    )
    commit_arg = WORKING_TREE_REF if options.worktree else options.commit_ref
    resolved_ref, prov = compute_provenance_for_target(
        provider,
        commit_arg,
        options.target_file,
        engine=engine,
        old_path=options.old_path,
        is_constant_state_reset=is_constant_state_reset,
        has_domain_restriction=has_domain_restriction,
    )
    is_proof = disposition_kind == "anchored_proof"
    anchors, hunks, exemptions = load_anchor_bundle(
        options.anchors_file,
        options.inline_anchors if is_proof else (),
        default_file=prov.rel_path,
    )
    diff_span = _resolve_target_diff_span(ctx,
                                          options,
                                          prov.rel_path,
                                          resolved_ref,
                                          old_path=prov.old_path)
    if not hunks and diff_span is not None and not diff_span.is_binary:
        hunks = build_stateful_hunk_spans(diff_span)
    try:
        disp = FileCoverageDisposition(
            file_path=prov.rel_path,
            disposition_kind=disposition_kind,  # type: ignore[arg-type]
            proof_mode=proof_mode,  # type: ignore[arg-type]
            old_path=prov.old_path,
            is_file_deletion=prov.is_deleted,
            stateful_hunks=hunks,
            anchors=anchors if is_proof else (),
            exemptions=exemptions if is_proof else (),
            boundary_reason=boundary_reason,
            is_constant_state_reset=prov.is_constant_state_reset,
            has_domain_restriction=prov.has_domain_restriction,
        )
    except ValueError as exc:
        raise UsageError(
            f"Invalid receipt disposition: {exc}",
            remediation="Verify proof_mode, anchors, and hunk arguments.",
            cause=exc,
        ) from exc
    if verify_anchors:
        StateAnchorChecker().check_file_disposition(
            disp,
            diff_span=diff_span,
            commit_provider=provider,
            commit_sha=resolved_ref,
        ).raise_for_violations()
    receipt = AuthoringFileReceipt(
        provenance=prov,
        disposition=disp,
        artifact_refs=tuple(options.artifact_refs),
        created_at=utc_timestamp_iso(),
        metadata=dict(metadata or {}),
    )
    cache_root = default_formal_cache_dir(ctx, options.receipt_cache_dir)
    saved = save_authoring_receipt(cache_root, receipt, fsync=options.fsync)
    return _summarize_written_receipt(saved, receipt, resolved_ref)


def write_authoring_proof_receipt(
    ctx: ExecutionContext,
    *,
    engine: FormalEngine,
    options: AuthoringReceiptOptions,
    metadata: Mapping[str, Any] | None = None,
    provider_factory: ProviderFactory | None = None,
) -> dict[str, Any]:
    """Computes provenance and writes a verified `AuthoringFileReceipt`."""
    return _persist_authoring_receipt(
        ctx,
        engine=engine,
        options=options,
        disposition_kind="anchored_proof",
        proof_mode=options.proof_mode,
        is_constant_state_reset=options.is_constant_state_reset,
        has_domain_restriction=options.has_domain_restriction,
        verify_anchors=options.verify_anchors,
        metadata=metadata,
        provider_factory=provider_factory,
    )


def write_boundary_receipt(
    ctx: ExecutionContext,
    *,
    options: AuthoringReceiptOptions,
    engine: FormalEngine = "boundary",
    metadata: Mapping[str, Any] | None = None,
    provider_factory: ProviderFactory | None = None,
) -> dict[str, Any]:
    """Computes provenance and writes an `inconclusive_boundary` receipt."""
    reason = options.boundary_reason.strip()
    if len(reason) < MIN_BOUNDARY_REASON_LEN:
        raise UsageError(
            f"Boundary reason must be at least {MIN_BOUNDARY_REASON_LEN} "
            f"characters (got {len(reason)}).",
            remediation=("Explain the exact solver/domain limitation and "
                         "verification boundary clearly."),
        )
    out = _persist_authoring_receipt(
        ctx,
        engine=engine,
        options=options,
        disposition_kind="degraded_boundary",
        proof_mode="inconclusive_boundary",
        boundary_reason=reason,
        verify_anchors=False,
        metadata=metadata,
        provider_factory=provider_factory,
    )
    out["boundary_reason"] = reason
    return out


def _is_darwin_system_symlink(path: Path) -> bool:
    """True for macOS `/tmp`, `/var`, and `/etc`, which link into `/private`."""
    return sys.platform == "darwin" and path in _DARWIN_SYSTEM_SYMLINKS


def _reject_symlink_components(
    raw_path: Path,
    *,
    base_dir: Path | None,
    label: str,
) -> None:
    cur = base_dir if base_dir is not None else Path(raw_path.anchor)
    parts = raw_path.parts if base_dir is not None else raw_path.parts[1:]
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            continue
        cur = cur / part
        if base_dir is None and _is_darwin_system_symlink(cur):
            continue
        if cur.is_symlink():
            raise FormalGateError(
                f"Refusing symlink component in {label} path: {cur}",
                error_code="RECEIPT_SYMLINK_REJECTED",
                remediation=f"Pass a non-symlink destination path for {label}.",
            )


def write_verdict_json_file(
    raw_dest: str,
    json_text: str,
    *,
    fsync: bool = False,
    label: str = "verdict receipt",
) -> Path:
    """Atomically writes a UTF-8 verdict JSON file rejecting symlinks."""
    raw_path = Path(clean_path_str(raw_dest, label=label)).expanduser()
    base_dir = None if raw_path.is_absolute() else Path(os.getcwd())
    _reject_symlink_components(raw_path, base_dir=base_dir, label=label)
    anchored = raw_path if base_dir is None else base_dir / raw_path
    dest = Path(os.path.abspath(os.fspath(anchored)))
    parent = dest.parent
    if _is_darwin_system_symlink(parent):
        # The atomic writer refuses a symlinked root, so `/tmp/rg.json` must
        # be written through the real `/private/tmp` directory.
        parent = parent.resolve()
    return atomic_write_utf8_no_symlink(
        parent,
        parent / dest.name,
        json_text + ("" if json_text.endswith("\n") else "\n"),
        fsync=fsync,
        label=label,
    )
