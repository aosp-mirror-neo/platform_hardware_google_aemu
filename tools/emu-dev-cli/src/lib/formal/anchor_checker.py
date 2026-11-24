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
"""Pure zero-I/O universal per-`StatefulHunkSpan` `StateAnchorChecker`."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from lib.commit_provider_types import (
    CommitFileProvider,
    DEFAULT_MAX_BLOB_BYTES,
)
from lib.formal.anchor_hunk_rules import (
    HunkCheckContext,
    check_equivalence_hunk,
    check_transition_hunk,
)
from lib.formal.anchor_parity import (
    accept_hunk_exemption,
    check_degraded_disposition,
    check_diff_metadata_parity,
    collect_hunk_indices,
    index_exemptions,
    reconcile_hunks_with_diff,
)
from lib.formal.anchor_primitives import (
    ProofMode,
    UNSET,
    UnsetType,
    normalize_path_map,
    normalize_relative_path,
    require_bool,
    require_int,
    split_blob_lines,
)
from lib.formal.anchor_text_verifier import (
    _BlobTextResolver,
    build_stateful_hunk_spans,
    verify_anchor_against_text,
)
from lib.formal.anchor_types import StatefulHunkSpan, SymbolAnchor
from lib.formal.coverage_map_types import (
    AnchorCheckResult,
    AnchorViolation,
    FileCoverageDisposition,
    ReceiptCoverageMap,
)
from lib.formal.diff_span_types import FileDiffLineSpans

__PURE_ZERO_IO__: Final[bool] = True


def _resolve_pre_path(
    disp: FileCoverageDisposition,
    diff_span: FileDiffLineSpans | None,
) -> str:
    """Returns canonical expected pre-image path (authoritative diff first)."""
    if diff_span is not None and diff_span.old_path is not None:
        return diff_span.old_path
    if disp.old_path is not None:
        return disp.old_path
    return disp.file_path


@dataclass(frozen=True)
class StateAnchorChecker:
    """Verifies universal per-`StatefulHunkSpan` anchor & exemption coverage.

    By default `require_full_line_coverage=False` matches the specification
    contract requiring every `StatefulHunkSpan` to *intersect* at least one
    verified formal anchor (directly or via its enclosing routine/type span).
    When passing unified diffs with context (`-U>0`), callers should either use
    zero-context hunks (`-U0`) or set `require_full_line_coverage=True` so two
    unrelated adjacent routines merged into one hunk both require anchor span
    coverage.
    """

    allow_enclosing_span: bool = True
    require_full_line_coverage: bool = False
    verify_symbol_tokens: bool = True
    allow_degraded_boundary: bool = True
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "allow_enclosing_span",
            require_bool(self.allow_enclosing_span,
                         label="allow_enclosing_span"))
        object.__setattr__(
            self, "require_full_line_coverage",
            require_bool(self.require_full_line_coverage,
                         label="require_full_line_coverage"))
        object.__setattr__(
            self, "verify_symbol_tokens",
            require_bool(self.verify_symbol_tokens,
                         label="verify_symbol_tokens"))
        object.__setattr__(
            self, "allow_degraded_boundary",
            require_bool(self.allow_degraded_boundary,
                         label="allow_degraded_boundary"))
        object.__setattr__(
            self, "max_blob_bytes",
            require_int(self.max_blob_bytes, label="max_blob_bytes", minimum=1))

    def _validate_anchors(
        self,
        disp: FileCoverageDisposition,
        expected_pre: str,
        resolver: _BlobTextResolver,
        violations: list[AnchorViolation],
    ) -> tuple[tuple[SymbolAnchor, ...], tuple[SymbolAnchor, ...]]:
        valid_pre: list[SymbolAnchor] = []
        valid_post: list[SymbolAnchor] = []
        for anchor in disp.anchors:
            role = anchor.image_role
            exp = expected_pre if role == "pre" else disp.file_path
            if anchor.file_path != exp:
                violations.append(
                    AnchorViolation(
                        code="ANCHOR_PATH_MISMATCH",
                        file_path=anchor.file_path,
                        image_role=role,
                        symbol_name=anchor.symbol_name,
                        message=(f"{role}-image anchor targets "
                                 f"{anchor.file_path!r}, expected {exp!r}."),
                        remediation=f"Update anchor path to {exp!r}.",
                        details={
                            "actual_path": anchor.file_path,
                            "expected_path": exp,
                        },
                    ))
                continue
            enabled, blob = resolver.try_load(role, anchor.file_path)
            if enabled:
                errs = verify_anchor_against_text(
                    anchor,
                    blob,
                    expected_path=None,
                    verify_symbol_token=self.verify_symbol_tokens,
                )
                if errs:
                    violations.extend(errs)
                    continue
            if role == "pre":
                valid_pre.append(anchor)
            else:
                valid_post.append(anchor)
        return tuple(valid_pre), tuple(valid_post)

    def _blob_line_count(
        self,
        resolver: _BlobTextResolver,
        role: Literal["pre", "post"],
        path: str,
    ) -> int | None:
        enabled, blob = resolver.try_load(role, path)
        return len(
            split_blob_lines(blob)) if enabled and blob is not None else None

    def _check_disposition(
        self,
        disp: FileCoverageDisposition,
        hunks_override: tuple[StatefulHunkSpan, ...] | None,
        diff_span: FileDiffLineSpans | None,
        resolver: _BlobTextResolver,
        covered: dict[tuple[str, int], str],
        violations: list[AnchorViolation],
    ) -> None:
        fp = disp.file_path
        if disp.disposition_kind == "degraded_boundary":
            check_degraded_disposition(
                disp,
                allow_degraded_boundary=self.allow_degraded_boundary,
                violations=violations,
            )
            return
        if diff_span is not None:
            if diff_span.is_binary:
                violations.append(
                    AnchorViolation(
                        code="BINARY_FILE_UNANCHORABLE",
                        file_path=fp,
                        message=(f"Binary diff for {fp!r} cannot be anchored "
                                 "by text line spans."),
                        remediation="Record a degraded_boundary disposition.",
                    ))
                return
            check_diff_metadata_parity(disp, diff_span, violations)
            authoritative = build_stateful_hunk_spans(diff_span)
            if hunks_override is not None:
                hunks = reconcile_hunks_with_diff(fp, hunks_override,
                                                  authoritative, violations)
            elif disp.stateful_hunks:
                hunks = reconcile_hunks_with_diff(fp, disp.stateful_hunks,
                                                  authoritative, violations)
            else:
                hunks = authoritative
            known = {h.hunk_index for h in hunks}
        else:
            hunks = (hunks_override
                     if hunks_override is not None else disp.stateful_hunks)
            known = collect_hunk_indices(disp, hunks, violations)
        exemptions = index_exemptions(disp, known, violations)
        if disp.disposition_kind == "approved_ring2_exemption":
            if disp.proof_mode != "not_state_mutating":
                violations.append(
                    AnchorViolation(
                        code="INVALID_DISPOSITION_MODE",
                        file_path=fp,
                        message=(f"approved_ring2_exemption needs "
                                 f"'not_state_mutating', got "
                                 f"{disp.proof_mode!r}."),
                        remediation="Set proof_mode='not_state_mutating'.",
                    ))
                return
            for hunk in hunks:
                hi = hunk.hunk_index
                ex = exemptions.get(hi)
                if ex is None:
                    code = ("RING1_EXEMPTION_FORBIDDEN"
                            if hunk.is_ring1 else "UNCOVERED_HUNK")
                    violations.append(
                        AnchorViolation(
                            code=code,
                            file_path=fp,
                            hunk_index=hi,
                            message=(f"Hunk #{hi} ({hunk.ring}) missing "
                                     "approved exemption."),
                            remediation="Anchor Ring-1 hunks or verify "
                            "Ring-2 exemptions.",
                        ))
                elif accept_hunk_exemption(hunk, ex, violations):
                    covered[(fp, hi)] = "exempted"
            return
        if disp.proof_mode not in ("state_transition_proof",
                                   "equivalence_proof"):
            violations.append(
                AnchorViolation(
                    code="INVALID_DISPOSITION_MODE",
                    file_path=fp,
                    message=(f"anchored_proof needs 'state_transition_proof' "
                             f"or 'equivalence_proof', got "
                             f"{disp.proof_mode!r}."),
                    remediation="Use a supported anchored proof_mode.",
                ))
            return
        is_del = (diff_span.is_deletion
                  if diff_span is not None else disp.is_file_deletion)
        pre_path = _resolve_pre_path(disp, diff_span)
        valid_pre, valid_post = self._validate_anchors(disp, pre_path, resolver,
                                                       violations)
        if not hunks:
            if not disp.anchors:
                violations.append(
                    AnchorViolation(
                        code="NO_ANCHORS_IN_PROOF",
                        file_path=fp,
                        message="anchored_proof has no anchors or hunks.",
                        remediation="Attach verified symbol anchor(s).",
                    ))
                return
            if disp.proof_mode == "equivalence_proof":
                if not valid_pre:
                    violations.append(
                        AnchorViolation(
                            code="MISSING_EQUIVALENCE_PRE_ANCHOR",
                            file_path=fp,
                            image_role="pre",
                            message=(f"Zero-hunk equivalence_proof for {fp!r} "
                                     f"lacks a verified pre-image anchor on "
                                     f"{pre_path!r}."),
                            remediation=f"Add pre-image anchor on {pre_path!r}.",
                        ))
                if is_del or not valid_post:
                    violations.append(
                        AnchorViolation(
                            code="MISSING_EQUIVALENCE_POST_ANCHOR",
                            file_path=fp,
                            image_role="post",
                            message=(f"Zero-hunk equivalence_proof for {fp!r} "
                                     "lacks a verified post-image anchor."),
                            remediation=f"Add post-image anchor on {fp!r}.",
                        ))
            return
        active = [h for h in hunks if h.hunk_index not in exemptions]
        is_eq = disp.proof_mode == "equivalence_proof"
        is_add = diff_span is not None and diff_span.is_addition
        need_pre = (not is_add) and any(
            (is_eq or is_del or h.is_file_deletion) and
            not h.pre_removed_lines and h.old_count == 0 for h in active)
        pre_count = (self._blob_line_count(resolver, "pre", pre_path)
                     if need_pre else None)
        need_post = (not is_del) and any(not h.post_added_lines and (
            (is_eq and h.new_count == 0) or bool(h.pre_removed_lines))
                                         for h in active)
        post_count = (self._blob_line_count(resolver, "post", fp)
                      if need_post else None)
        ctx = HunkCheckContext(
            disposition=disp,
            expected_pre=pre_path,
            is_file_deletion=is_del,
            valid_pre=valid_pre,
            valid_post=valid_post,
            pre_count=pre_count,
            post_count=post_count,
            include_enclosing=self.allow_enclosing_span,
            require_full=self.require_full_line_coverage,
        )
        rule_fn = (check_equivalence_hunk if disp.proof_mode
                   == "equivalence_proof" else check_transition_hunk)
        for hunk in hunks:
            hi = hunk.hunk_index
            if hi in exemptions:
                if accept_hunk_exemption(hunk, exemptions[hi], violations):
                    covered[(fp, hi)] = "exempted"
                continue
            rule_fn(ctx, hunk, covered, violations)

    def check_coverage_map(
        self,
        coverage_map: ReceiptCoverageMap,
        *,
        required_files: Iterable[str] | None = None,
        hunks_by_file: Mapping[str, Sequence[StatefulHunkSpan]] | None = None,
        diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
        pre_texts: Mapping[str, str | None] | None = None,
        post_texts: Mapping[str, str | None] | None = None,
        commit_provider: CommitFileProvider | None = None,
        commit_sha: str | None = None,
    ) -> AnchorCheckResult:
        """Checks every required stateful file and hunk in `coverage_map`.

        Raises:
            ValueError: On invalid/colliding normalized path keys in
                `diffs_by_file`, `hunks_by_file`, `pre_texts`, or `post_texts`,
                or invalid/mismatched `FileDiffLineSpans` entries in
                `diffs_by_file`.
            FormalGateError: On missing `commit_sha` or `CommitFileProvider`
                errors.
        """
        resolver = _BlobTextResolver(
            pre_texts=pre_texts,
            post_texts=post_texts,
            commit_provider=commit_provider,
            commit_sha=commit_sha,
            max_blob_bytes=self.max_blob_bytes,
        )
        violations: list[AnchorViolation] = []
        covered: dict[tuple[str, int], str] = {}
        norm_diffs: dict[str, FileDiffLineSpans] = {}
        if diffs_by_file is not None:
            for norm_key, span in normalize_path_map(
                    diffs_by_file, label="diffs_by_file").items():
                if not isinstance(span, FileDiffLineSpans):
                    raise ValueError(
                        f"Invalid diff span for {norm_key!r}: expected "
                        f"FileDiffLineSpans, got {type(span).__name__}.")
                if norm_key != span.canonical_path:
                    raise ValueError(
                        f"diffs_by_file key {norm_key!r} does not match "
                        f"span canonical_path {span.canonical_path!r}.")
                norm_diffs[norm_key] = span
        norm_hunks: dict[str, tuple[StatefulHunkSpan, ...]] = {}
        if hunks_by_file is not None:
            for k, v in normalize_path_map(hunks_by_file,
                                           label="hunks_by_file").items():
                norm_hunks[k] = tuple(v)
        req_set = set(norm_hunks.keys())
        if required_files is not None:
            for raw in required_files:
                req_set.add(normalize_relative_path(raw, label="required_file"))
        for req_p in sorted(req_set):
            if req_p not in coverage_map:
                violations.append(
                    AnchorViolation(
                        code="MISSING_FILE_DISPOSITION",
                        file_path=req_p,
                        message=(f"Stateful file {req_p!r} missing from "
                                 "coverage map."),
                        remediation=f"Add disposition for {req_p!r}.",
                    ))
        for path, disp in coverage_map.dispositions.items():
            self._check_disposition(
                disp,
                norm_hunks.get(path),
                norm_diffs.get(path),
                resolver,
                covered,
                violations,
            )
        checked = tuple(sorted(set(coverage_map.files) | req_set))
        agg: ProofMode = (coverage_map.aggregate_mode()
                          if not violations else "advisory_unverified")
        return AnchorCheckResult(
            passed=not violations,
            violations=tuple(violations),
            covered_hunks=covered,
            checked_files=checked,
            aggregate_mode=agg,
        )

    def check_file_disposition(
        self,
        disposition: FileCoverageDisposition,
        *,
        hunks: Sequence[StatefulHunkSpan] | None = None,
        diff_span: FileDiffLineSpans | None = None,
        pre_text: str | None | Literal[UnsetType.TOKEN] = UNSET,
        post_text: str | None | Literal[UnsetType.TOKEN] = UNSET,
        commit_provider: CommitFileProvider | None = None,
        commit_sha: str | None = None,
    ) -> AnchorCheckResult:
        """Checks a single `FileCoverageDisposition` against hunks and blobs."""
        cov = ReceiptCoverageMap(
            dispositions={disposition.file_path: disposition})
        pre_map: dict[str, str | None] | None = None
        if not isinstance(pre_text, UnsetType):
            pre_map = {_resolve_pre_path(disposition, diff_span): pre_text}
        post_map: dict[str, str | None] | None = None
        if not isinstance(post_text, UnsetType):
            post_map = {disposition.file_path: post_text}
        return self.check_coverage_map(
            cov,
            hunks_by_file=({
                disposition.file_path: hunks
            } if hunks is not None else None),
            diffs_by_file=({
                disposition.file_path: diff_span
            } if diff_span is not None else None),
            pre_texts=pre_map,
            post_texts=post_map,
            commit_provider=commit_provider,
            commit_sha=commit_sha,
        )


__all__ = ["StateAnchorChecker"]
