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
"""Shared hermetic test doubles and builders for `lib.formal` unit tests."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import hashlib
import os
import tempfile
from typing import Any
import unittest
from unittest import mock

from core.actor_policy import ActorKind, ActorPolicy
from lib.commit_provider_types import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    CommitParentsInfo,
    DEFAULT_MAX_BLOB_BYTES,
    EncodingErrorMode,
    MergeCommitInChainError,
    PrePostFilePair,
    ShallowHistoryBoundaryError,
    TreeDiffEntry,
)
from lib.commit_tree_index import (
    git_blob_oid_bytes,
    glob_match_posix,
    validate_relative_repo_path,
)
from lib.dependency_graph import TreeSnapshotView
from lib.formal.anchors import (
    ApprovedHunkExemption,
    DiffHunkSpan,
    FileCoverageDisposition,
    FileDiffLineSpans,
    ReceiptCoverageMap,
    StatefulHunkSpan,
    SymbolAnchor,
)
from lib.formal.receipt_store import (
    AuthoringFileProvenance,
    AuthoringFileReceipt,
    B2CarryForwardDecision,
    CarriedForwardReceiptProvenance,
    FormalEngine,
    FormalProofReceipt,
    ImmutableOriginBaseline,
    VerifiedMode,
)
from lib.formal.red_green_types import (
    FailureKind,
    RedGreenPhase,
    RedGreenStatus,
    RunnerKind,
)
from lib.formal.red_green_verdict import RedGreenVerdict


def make_oid(tag: str, *, object_format: str = "sha1") -> str:
    """Returns a deterministic non-null 40-hex or 64-hex synthetic Git OID."""
    digest = hashlib.sha256(tag.encode("utf-8")).hexdigest()
    return digest if object_format == "sha256" else digest[:40]


def make_sha256(tag: str) -> str:
    """Returns a deterministic 64-hex SHA-256 hex digest for `tag`."""
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()


def make_symbol_anchor(
    file_path: str = "src/state.py",
    symbol_name: str = "transition",
    start_line: int = 1,
    end_line: int = 3,
    *,
    image_role: str = "post",
    formal_symbol: str = "Next",
    enclosing_start_line: int | None = None,
    enclosing_end_line: int | None = None,
    anchor_id: str = "",
) -> SymbolAnchor:
    """Constructs a valid `SymbolAnchor` with sensible defaults."""
    return SymbolAnchor(
        file_path=file_path,
        symbol_name=symbol_name,
        start_line=start_line,
        end_line=end_line,
        image_role=image_role,  # type: ignore[arg-type]
        formal_symbol=formal_symbol,
        enclosing_start_line=enclosing_start_line,
        enclosing_end_line=enclosing_end_line,
        anchor_id=anchor_id,
    )


def make_stateful_hunk(
    file_path: str = "src/state.py",
    hunk_index: int = 0,
    *,
    ring: str = "ring1",
    old_path: str | None = None,
    pre_removed_lines: Sequence[int] = (),
    post_added_lines: Sequence[int] = (2,),
    old_start: int = 1,
    old_count: int = 1,
    new_start: int = 1,
    new_count: int = 2,
    is_file_deletion: bool = False,
    enclosing_symbol: str = "transition",
    description: str = "",
) -> StatefulHunkSpan:
    """Constructs a valid `StatefulHunkSpan` for tests."""
    return StatefulHunkSpan(
        file_path=file_path,
        hunk_index=hunk_index,
        ring=ring,  # type: ignore[arg-type]
        old_path=old_path,
        pre_removed_lines=tuple(pre_removed_lines),
        post_added_lines=tuple(post_added_lines),
        old_start=old_start,
        old_count=old_count,
        new_start=new_start,
        new_count=new_count,
        is_file_deletion=is_file_deletion,
        enclosing_symbol=enclosing_symbol,
        description=description,
    )


def make_file_disposition(
    file_path: str = "src/state.py",
    *,
    disposition_kind: str = "anchored_proof",
    proof_mode: VerifiedMode = "state_transition_proof",
    old_path: str | None = None,
    is_file_deletion: bool = False,
    stateful_hunks: Sequence[StatefulHunkSpan] | None = None,
    anchors: Sequence[SymbolAnchor] | None = None,
    exemptions: Sequence[ApprovedHunkExemption] = (),
    is_constant_state_reset: bool = False,
    has_domain_restriction: bool = False,
    boundary_reason: str = "",
) -> FileCoverageDisposition:
    """Constructs a valid `FileCoverageDisposition` with matching defaults."""
    if stateful_hunks is None:
        hunks: tuple[StatefulHunkSpan, ...] = (make_stateful_hunk(file_path),)
    else:
        hunks = tuple(stateful_hunks)
    if anchors is None:
        if disposition_kind == "anchored_proof":
            anchor_list: tuple[SymbolAnchor,
                               ...] = (make_symbol_anchor(file_path),)
        else:
            anchor_list = ()
    else:
        anchor_list = tuple(anchors)
    return FileCoverageDisposition(
        file_path=file_path,
        disposition_kind=disposition_kind,  # type: ignore[arg-type]
        proof_mode=proof_mode,
        old_path=old_path,
        is_file_deletion=is_file_deletion,
        stateful_hunks=hunks,
        anchors=anchor_list,
        exemptions=tuple(exemptions),
        is_constant_state_reset=is_constant_state_reset,
        has_domain_restriction=has_domain_restriction,
        boundary_reason=boundary_reason,
    )


def make_diff_span(
    path: str = "src/state.py",
    *,
    old_path: str | None = None,
    post_added_lines: Iterable[int] = (2,),
    pre_removed_lines: Iterable[int] = (),
    old_start: int = 1,
    old_count: int = 1,
    new_start: int = 1,
    new_count: int = 2,
    is_deletion: bool = False,
    is_addition: bool = False,
) -> FileDiffLineSpans:
    """Builds a minimal `FileDiffLineSpans` for single-hunk file changes."""
    hunk = DiffHunkSpan(
        hunk_index=0,
        old_start=0 if is_addition else old_start,
        old_count=0 if is_addition else old_count,
        new_start=0 if is_deletion else new_start,
        new_count=0 if is_deletion else new_count,
        pre_removed_lines=tuple(pre_removed_lines),
        post_added_lines=tuple(post_added_lines),
    )
    if is_deletion:
        return FileDiffLineSpans(
            old_path=old_path or path,
            new_path=None,
            hunks=(hunk,),
            status="deleted",
        )
    if is_addition:
        return FileDiffLineSpans(
            old_path=None,
            new_path=path,
            hunks=(hunk,),
            status="added",
        )
    if old_path is not None and old_path != path:
        return FileDiffLineSpans(
            old_path=old_path,
            new_path=path,
            hunks=(hunk,),
            status="renamed",
            is_rename=True,
        )
    return FileDiffLineSpans(
        old_path=path,
        new_path=path,
        hunks=(hunk,),
        status="modified",
    )


def make_authoring_provenance(
    rel_path: str = "src/state.py",
    *,
    pre_blob_sha: str | None = None,
    post_blob_sha_or_deleted: str | None = None,
    dependency_tree_digest: str | None = None,
    engine: FormalEngine = "tlc",
    is_constant_state_reset: bool = False,
    has_domain_restriction: bool = False,
    old_path: str | None = None,
    added_file: bool = False,
) -> AuthoringFileProvenance:
    """Constructs an `AuthoringFileProvenance` with deterministic OIDs."""
    pre = (None if added_file else
           (pre_blob_sha or make_oid(f"pre:{rel_path}")))
    post = post_blob_sha_or_deleted or make_oid(f"post:{rel_path}")
    dep = dependency_tree_digest or make_sha256(f"deps:{rel_path}")
    return AuthoringFileProvenance(
        rel_path=rel_path,
        pre_blob_sha=pre,
        post_blob_sha_or_deleted=post,
        dependency_tree_digest=dep,
        engine=engine,
        is_constant_state_reset=is_constant_state_reset,
        has_domain_restriction=has_domain_restriction,
        old_path=old_path,
    )


def make_authoring_receipt(
    rel_path: str = "src/state.py",
    *,
    provenance: AuthoringFileProvenance | None = None,
    disposition: FileCoverageDisposition | None = None,
    engine: FormalEngine = "tlc",
    proof_mode: VerifiedMode = "state_transition_proof",
    is_constant_state_reset: bool = False,
    has_domain_restriction: bool = False,
    stage2_scope_audit_verified: bool = False,
    stage2_scope_audit_reason: str = "",
) -> AuthoringFileReceipt:
    """Constructs a coherent `AuthoringFileReceipt` for tests."""
    prov = provenance or make_authoring_provenance(
        rel_path,
        engine=engine,
        is_constant_state_reset=is_constant_state_reset,
        has_domain_restriction=has_domain_restriction,
    )
    disp = disposition or make_file_disposition(
        prov.rel_path,
        old_path=prov.old_path,
        is_file_deletion=prov.is_deleted,
        proof_mode=proof_mode,
        is_constant_state_reset=prov.is_constant_state_reset,
        has_domain_restriction=prov.has_domain_restriction,
    )
    return AuthoringFileReceipt(
        provenance=prov,
        disposition=disp,
        stage2_scope_audit_verified=stage2_scope_audit_verified,
        stage2_scope_audit_reason=stage2_scope_audit_reason,
    )


def make_origin_baseline(
    *,
    origin_commit_sha: str | None = None,
    origin_parent_sha: str | None = None,
    origin_patch_id: str = "",
    origin_stateful_files: Iterable[str] = ("src/state.py",),
    origin_stateful_deps: Iterable[str] = (),
    root_commit: bool = False,
) -> ImmutableOriginBaseline:
    """Constructs an `ImmutableOriginBaseline` with deterministic OIDs."""
    commit = origin_commit_sha or make_oid("origin_commit")
    parent = None if root_commit else (origin_parent_sha or
                                       make_oid("origin_parent"))
    return ImmutableOriginBaseline(
        origin_commit_sha=commit,
        origin_parent_sha=parent,
        origin_patch_id=origin_patch_id,
        origin_stateful_files=frozenset(origin_stateful_files),
        origin_stateful_deps=frozenset(origin_stateful_deps),
    )


def make_b2_decision(
    *,
    allowed: bool = True,
    invalidation_reason: str = "",
    conflicting_dependency_paths: Iterable[str] = (),
    origin_parent_sha: str | None = None,
    candidate_parent_sha: str | None = None,
    hop_count: int = 1,
) -> B2CarryForwardDecision:
    """Constructs a `B2CarryForwardDecision` with optional defaults."""
    return B2CarryForwardDecision(
        allowed=allowed,
        invalidation_reason=invalidation_reason,
        conflicting_dependency_paths=tuple(conflicting_dependency_paths),
        origin_parent_sha=origin_parent_sha,
        candidate_parent_sha=candidate_parent_sha,
        hop_count=hop_count,
    )


def make_formal_proof_receipt(
    commit_sha: str | None = None,
    *,
    parent_sha: str | None = None,
    root_commit: bool = False,
    verified_mode: VerifiedMode = "state_transition_proof",
    would_block_under_enforce: bool = False,
    coverage_map: ReceiptCoverageMap | None = None,
    authoring_provenance: Mapping[str, AuthoringFileProvenance] | None = None,
    b2_carry_forward: CarriedForwardReceiptProvenance | None = None,
    blocking_finding_count: int = 0,
    boundary_reason: str = "",
    boundary_evidence_commit_sha: str | None = None,
    has_commit_boundary_test_delta: bool = False,
    verifier_self_modified_files: Iterable[str] = (),
    stage2_scope_audited_files: Iterable[str] = (),
    patch_id: str = "",
    change_key: str = "I0123456789abcdef0123456789abcdef01234567",
    recorded_at: str = "2026-11-20T00:00:00Z",
    formal_scratch_dir: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> FormalProofReceipt:
    """Constructs a valid `FormalProofReceipt` with clean defaults."""
    c_sha = commit_sha or make_oid("commit")
    p_sha = None if root_commit else (parent_sha or make_oid("parent"))
    cov = coverage_map
    if cov is None:
        if verified_mode in ("stateless_fast_skip", "advisory_unverified"):
            cov = ReceiptCoverageMap()
        elif verified_mode == "inconclusive_boundary":
            cov = ReceiptCoverageMap(
                dispositions={
                    "src/state.py":
                        make_file_disposition(
                            "src/state.py",
                            disposition_kind="degraded_boundary",
                            proof_mode="inconclusive_boundary",
                            anchors=(),
                            boundary_reason=boundary_reason or
                            "external native boundary requires runtime sweep",
                        )
                })
        elif verified_mode == "not_state_mutating":
            cov = ReceiptCoverageMap(
                dispositions={
                    "src/state.py":
                        make_file_disposition(
                            "src/state.py",
                            disposition_kind="approved_ring2_exemption",
                            proof_mode="not_state_mutating",
                            anchors=(),
                        )
                })
        else:
            cov = ReceiptCoverageMap(
                dispositions={
                    "src/state.py":
                        make_file_disposition(
                            "src/state.py",
                            disposition_kind="anchored_proof",
                            proof_mode=verified_mode,
                        )
                })
    return FormalProofReceipt(
        commit_sha=c_sha,
        parent_sha=p_sha,
        verified_mode=verified_mode,
        would_block_under_enforce=would_block_under_enforce,
        coverage_map=cov,
        authoring_provenance=authoring_provenance or {},
        b2_carry_forward=b2_carry_forward,
        blocking_finding_count=blocking_finding_count,
        boundary_reason=boundary_reason,
        boundary_evidence_commit_sha=boundary_evidence_commit_sha,
        has_commit_boundary_test_delta=has_commit_boundary_test_delta,
        verifier_self_modified_files=frozenset(verifier_self_modified_files),
        stage2_scope_audited_files=frozenset(stage2_scope_audited_files),
        patch_id=patch_id,
        change_key=change_key,
        recorded_at=recorded_at,
        formal_scratch_dir=formal_scratch_dir,
        metadata=metadata or {},
    )


def make_red_green_verdict(
    commit_sha: str,
    *,
    phase: RedGreenPhase = RedGreenPhase.GREEN,
    status: RedGreenStatus = RedGreenStatus.GREEN_CONFIRMED,
    passed: bool = True,
) -> RedGreenVerdict:
    """Constructs a commit-bound `RedGreenVerdict` for formal gate tests."""
    is_red = status is RedGreenStatus.RED_CONFIRMED
    return RedGreenVerdict(
        phase=phase,
        status=status,
        passed=passed,
        runner_kind=RunnerKind.BAZEL,
        original_argv=("bazel", "test", "//x:t"),
        effective_argv=("bazel", "test", "--nocache_test_results", "//x:t"),
        returncode=1 if is_red else 0,
        failure_kind=(FailureKind.ASSERTION_FAILURE
                      if is_red else FailureKind.PASSED),
        commit_sha=commit_sha,
    )


def isolate_state_proof_check(
    test_case: unittest.TestCase,
    *,
    state_gate_mode: str = "ADVISORY",
) -> mock.MagicMock:
    """Keeps default `StateProofReceiptCheck` runs hermetic for `test_case`.

    Points the default receipt cache at a temp dir and pins the resolved host
    actor to a synthetic human policy, so real-repo pre-upload runs neither
    probe the host identity nor write under `~/.cache`. Returns the patched
    `resolve_actor_policy` mock.
    """
    cache_dir = tempfile.TemporaryDirectory()
    test_case.addCleanup(cache_dir.cleanup)
    env_patch = mock.patch.dict(os.environ,
                                {"EMU_DEV_CLI_HARNESS_DIR": cache_dir.name})
    env_patch.start()
    test_case.addCleanup(env_patch.stop)
    actor_patch = mock.patch(
        "commands.gerrit.stack.state_proof_adapter.resolve_actor_policy",
        return_value=ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN,
                                             state_gate_mode=state_gate_mode),
    )
    resolver = actor_patch.start()
    test_case.addCleanup(actor_patch.stop)
    return resolver


class InMemoryCommitFileProvider(CommitFileProvider):
    """Hermetic in-memory `CommitFileProvider` double for `lib.formal` tests."""

    def __init__(
        self,
        *,
        object_format: str = "sha1",
    ) -> None:
        self.object_format: str = object_format
        self._trees: dict[str, dict[str, bytes]] = {}
        self._parents: dict[str, tuple[str, ...]] = {}
        self._shallow: set[str] = set()
        self._missing_objects: set[str] = set()
        self._fail_reads: set[tuple[str, str]] = set()
        self.calls: list[tuple[str, str, str]] = []

    def add_commit(
            self,
            commit_sha: str,
            files: Mapping[str, str | bytes],
            *,
            parents: Sequence[str] = (),
            shallow_graft: bool = False,
    ) -> str:
        """Registers a synthetic commit tree snapshot in memory."""
        oid = commit_sha.lower()
        tree: dict[str, bytes] = {}
        for raw_path, content in files.items():
            norm = validate_relative_repo_path(raw_path)
            raw_bytes = (content if isinstance(content, bytes) else
                         content.encode("utf-8"))
            tree[norm] = raw_bytes
        self._trees[oid] = tree
        self._parents[oid] = tuple(p.lower() for p in parents)
        if shallow_graft:
            self._shallow.add(oid)
        self._missing_objects.discard(oid)
        return oid

    def mark_missing(self, commit_sha: str) -> None:
        """Marks `commit_sha` as unreachable (`cat-file -e` returns False)."""
        oid = commit_sha.lower()
        self._missing_objects.add(oid)
        self._trees.pop(oid, None)

    def mark_read_error(self, commit_sha: str, rel_path: str) -> None:
        """Injects a `CommitFileProviderError` when reading `(sha, path)`."""
        self._fail_reads.add(
            (commit_sha.lower(), validate_relative_repo_path(rel_path)))

    def _canonical_ref(self, commit_ref: str) -> str:
        stripped = commit_ref.strip()
        if stripped.endswith("^{commit}"):
            stripped = stripped[:-len("^{commit}")]
        return stripped.lower()

    def object_exists(self, object_ref: str) -> bool:
        """Returns True if `object_ref` exists and is not marked missing."""
        oid = self._canonical_ref(object_ref)
        self.calls.append(("object_exists", oid, ""))
        return oid in self._trees and oid not in self._missing_objects

    def get_commit_parents(self, commit_sha: str) -> CommitParentsInfo:
        """Returns `CommitParentsInfo` for `commit_sha`."""
        oid = self._canonical_ref(commit_sha)
        if oid not in self._trees:
            raise CommitFileProviderError(
                f"Unknown commit {commit_sha!r}.",
                error_code="COMMIT_NOT_FOUND",
            )
        pars = self._parents.get(oid, ())
        is_shallow = oid in self._shallow
        return CommitParentsInfo(
            commit_sha=oid,
            parents=pars,
            is_shallow_graft=is_shallow,
            is_root_commit=(not pars and not is_shallow),
        )

    def _require_linear_parent(self,
                               commit_sha: str) -> tuple[str | None, bool]:
        info = self.get_commit_parents(commit_sha)
        if len(info.parents) > 1:
            raise MergeCommitInChainError(
                f"Commit {info.commit_sha[:12]} is a merge commit.",
                commit_sha=info.commit_sha,
                parents=info.parents,
            )
        if info.is_shallow_graft:
            raise ShallowHistoryBoundaryError(
                f"Commit {info.commit_sha[:12]} is a shallow graft.",
                commit_sha=info.commit_sha,
            )
        if not info.parents:
            return None, True
        parent_oid = info.parents[0]
        if parent_oid not in self._trees:
            raise ShallowHistoryBoundaryError(
                f"Parent {parent_oid[:12]} missing locally.",
                commit_sha=info.commit_sha,
                missing_parent_sha=parent_oid,
            )
        return parent_oid, False

    def _require_tree(self, commit_sha: str) -> dict[str, bytes]:
        oid = self._canonical_ref(commit_sha)
        if oid not in self._trees:
            raise CommitFileProviderError(
                f"Commit {commit_sha!r} not found in InMemoryCommitFileProvider.",
                error_code="COMMIT_NOT_FOUND",
            )
        return self._trees[oid]

    def get_blob_oid(self, commit_sha: str, rel_path: str) -> str | None:
        """Returns framed Git blob OID for `rel_path` in `commit_sha`."""
        norm = validate_relative_repo_path(rel_path)
        tree = self._require_tree(commit_sha)
        raw = tree.get(norm)
        if raw is None:
            return None
        return git_blob_oid_bytes(raw, object_format=self.object_format)

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        norm = validate_relative_repo_path(rel_path)
        self.calls.append(("file_exists", commit_sha.lower(), norm))
        return norm in self._require_tree(commit_sha)

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        tree = self._require_tree(commit_sha)
        return tuple(
            sorted(p for p, raw in tree.items()
                   if raw and glob_match_posix(p, pattern)))

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        oid = self._canonical_ref(commit_sha)
        norm = validate_relative_repo_path(rel_path)
        self.calls.append(("read_blob_text", oid, norm))
        if (oid, norm) in self._fail_reads:
            raise CommitFileProviderError(
                f"Injected read failure for {oid[:12]}:{norm}.",
                error_code="INJECTED_READ_FAILURE",
            )
        tree = self._require_tree(oid)
        raw = tree.get(norm)
        if raw is None:
            return None
        if max_bytes is not None and len(raw) > max_bytes:
            raise BlobTooLargeError(
                f"Blob {norm!r} exceeds {max_bytes} bytes.",
                rel_path=norm,
                size_bytes=len(raw),
                max_bytes=max_bytes,
            )
        return raw.decode("utf-8", errors=encoding_errors)

    def read_pre_image(
        self,
        commit_sha: str,
        old_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        parent_oid, is_root = self._require_linear_parent(commit_sha)
        if is_root or parent_oid is None:
            return ""
        return self.read_blob_text(parent_oid,
                                   old_path,
                                   max_bytes=max_bytes,
                                   encoding_errors=encoding_errors)

    def read_post_image(
        self,
        commit_sha: str,
        new_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        return self.read_blob_text(commit_sha,
                                   new_path,
                                   max_bytes=max_bytes,
                                   encoding_errors=encoding_errors)

    def read_file_pair(
        self,
        commit_sha: str,
        *,
        old_path: str | None,
        new_path: str | None,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> PrePostFilePair:
        parent_oid, is_root = self._require_linear_parent(commit_sha)
        norm_old = (validate_relative_repo_path(old_path)
                    if old_path is not None else None)
        norm_new = (validate_relative_repo_path(new_path)
                    if new_path is not None else None)
        pre_text, pre_oid = None, None
        if norm_old is not None:
            if is_root or parent_oid is None:
                pre_text = ""
            else:
                pre_text = self.read_blob_text(parent_oid,
                                               norm_old,
                                               max_bytes=max_bytes,
                                               encoding_errors=encoding_errors)
                if pre_text is not None:
                    pre_oid = self.get_blob_oid(parent_oid, norm_old)
        post_text, post_oid = None, None
        if norm_new is not None:
            post_text = self.read_blob_text(commit_sha,
                                            norm_new,
                                            max_bytes=max_bytes,
                                            encoding_errors=encoding_errors)
            if post_text is not None:
                post_oid = self.get_blob_oid(commit_sha, norm_new)
        return PrePostFilePair(
            old_path=norm_old,
            new_path=norm_new,
            pre_text=pre_text,
            post_text=post_text,
            pre_blob_oid=pre_oid,
            post_blob_oid=post_oid,
            is_root_commit=is_root,
        )

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        del detect_renames, detect_copies
        map_a = self._require_tree(tree_a)
        map_b = self._require_tree(tree_b)
        entries: list[TreeDiffEntry] = []
        for path in sorted(set(map_a) | set(map_b)):
            raw_a = map_a.get(path)
            raw_b = map_b.get(path)
            if raw_a == raw_b:
                continue
            oid_a = (git_blob_oid_bytes(raw_a, object_format=self.object_format)
                     if raw_a is not None else None)
            oid_b = (git_blob_oid_bytes(raw_b, object_format=self.object_format)
                     if raw_b is not None else None)
            if raw_a is None:
                entries.append(
                    TreeDiffEntry("A", None, path, None, oid_b, "", "100644"))
            elif raw_b is None:
                entries.append(
                    TreeDiffEntry("D", path, None, oid_a, None, "100644", ""))
            else:
                entries.append(
                    TreeDiffEntry("M", path, path, oid_a, oid_b, "100644",
                                  "100644"))
        return tuple(entries)

    def build_tree_snapshot_view(
        self,
        commit_sha: str,
        *,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    ) -> TreeSnapshotView:
        oid = self._canonical_ref(commit_sha)
        tree = self._require_tree(oid)
        blob_oids = {
            p: git_blob_oid_bytes(raw, object_format=self.object_format)
            for p, raw in tree.items()
        }

        def _read(rel_path: str) -> str | None:
            try:
                return self.read_blob_text(oid,
                                           rel_path,
                                           max_bytes=max_blob_bytes)
            except (BlobTooLargeError, CommitFileProviderError):
                return None

        return TreeSnapshotView(
            paths=frozenset(tree.keys()),
            blob_oids=blob_oids,
            read_text_fn=_read,
        )


__all__ = [
    "InMemoryCommitFileProvider",
    "isolate_state_proof_check",
    "make_authoring_provenance",
    "make_authoring_receipt",
    "make_b2_decision",
    "make_diff_span",
    "make_file_disposition",
    "make_formal_proof_receipt",
    "make_oid",
    "make_origin_baseline",
    "make_red_green_verdict",
    "make_sha256",
    "make_stateful_hunk",
    "make_symbol_anchor",
]
