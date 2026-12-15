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
"""Pure zero-I/O enclosing context hydration and Stage-2 response parser."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any, Final

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
)
from lib.formal.anchor_primitives import (
    normalize_relative_path,
    split_blob_lines,
)
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.gate_v2_coordinator_primitives import (
    DEFAULT_CONTEXT_WINDOW_RADIUS,
    MAX_COMPANION_HEADER_LINES,
    MAX_ENCLOSING_CONTEXT_CHARS,
    Stage2AuditKind,
    normalize_audit_kind,
    validate_text_no_nul,
)
from lib.formal.gate_v2_coordinator_types import Stage2AuditVerdict
from lib.formal.gate_v2_solver_protocols import EnclosingFileContext
from lib.formal.receipt_primitives import normalize_git_oid

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)

_ALLOWED_ENVELOPE_KEYS: Final[frozenset[str]] = frozenset(
    {"exemption_decisions"})
_ALLOWED_ITEM_KEYS: Final[frozenset[str]] = frozenset(
    {"file", "verdict", "reason"})
_C_FAMILY_SOURCE_EXTS: Final[tuple[str, ...]] = (".cc", ".cpp", ".cxx", ".c")
_COMPANION_HEADER_EXTS: Final[tuple[str, ...]] = (".h", ".hpp", ".hh")
_NUL_REPLACEMENT: Final[str] = "\ufffd"


def _merge_line_windows(
    lines: Sequence[int],
    total_lines: int,
    radius: int,
) -> tuple[tuple[int, int], ...]:
    """Merges overlapping clamped `[lo, hi]` 1-based inclusive line windows."""
    if total_lines < 1:
        return ()
    if not lines:
        return ((1, min(total_lines, max(1, radius * 2))), )
    spans = sorted((max(1,
                        min(ln, total_lines) - radius),
                    min(total_lines,
                        max(1, min(ln, total_lines)) + radius))
                   for ln in lines)
    merged: list[tuple[int, int]] = [spans[0]]
    for lo, hi in spans[1:]:
        p_lo, p_hi = merged[-1]
        if lo <= p_hi + 1:
            merged[-1] = (p_lo, max(p_hi, hi))
        else:
            merged.append((lo, hi))
    return tuple(merged)


def _replace_nul_bytes(text: str, source: str, warnings: list[str]) -> str:
    """Replaces NUL bytes that `EnclosingFileContext` text fields reject.

    Git blobs decode with `errors='replace'`, which keeps `\\x00` verbatim, so
    an embedded NUL would otherwise abort hydration with a `ValueError`.
    """
    nul_count = text.count("\x00")
    if not nul_count:
        return text
    warnings.append(
        f"{source}: replaced {nul_count} NUL byte(s) with U+FFFD in context.")
    return text.replace("\x00", _NUL_REPLACEMENT)


def _read_companion_header(
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
    source_path: str,
    max_blob_bytes: int,
    warnings: list[str],
) -> tuple[str, str] | None:
    """Returns `(path, text)` of the first header paired with `source_path`."""
    posix = PurePosixPath(source_path)
    for ext in _COMPANION_HEADER_EXTS:
        sib = (posix.parent / f"{posix.stem}{ext}").as_posix()
        try:
            hdr = commit_file_provider.read_blob_text(commit_sha,
                                                      sib,
                                                      max_bytes=max_blob_bytes)
        except CommitFileProviderError as exc:
            warnings.append(f"companion read failed for {sib}: {exc.message}")
            return None
        if hdr is not None:
            return sib, hdr
    return None


def build_enclosing_file_context(
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
    diff_span: FileDiffLineSpans | None,
    *,
    file_path: str | None = None,
    old_path: str | None = None,
    is_file_deletion: bool = False,
    radius: int = DEFAULT_CONTEXT_WINDOW_RADIUS,
    max_chars: int = MAX_ENCLOSING_CONTEXT_CHARS,
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
) -> EnclosingFileContext:
    """Hydrates clamped enclosing source windows and paired `.h`/`.hpp`."""
    clean_sha = normalize_git_oid(commit_sha, label="commit_sha")
    eff_new = (diff_span.new_path if diff_span is not None else
               (None if is_file_deletion else file_path))
    eff_old = (diff_span.old_path if diff_span is not None else
               (old_path or file_path))
    canon = (diff_span.canonical_path if diff_span is not None else
             normalize_relative_path(file_path or old_path or "",
                                     label="file_path"))
    is_del = (diff_span.is_deletion
              if diff_span is not None else is_file_deletion)
    warnings: list[str] = []
    pre_text: str | None = None
    post_text: str | None = None
    try:
        pair = commit_file_provider.read_file_pair(
            clean_sha,
            old_path=eff_old,
            new_path=None if is_del else (eff_new or canon),
            max_bytes=max_blob_bytes,
        )
        pre_text = pair.pre_text
        post_text = pair.post_text
    except CommitFileProviderError as exc:
        warnings.append(f"read_file_pair failed for {canon}: {exc.message}")

    active_text = pre_text if (is_del or post_text is None) else post_text
    windows: tuple[tuple[int, int], ...] = ()
    sections: list[str] = []
    if active_text is not None:
        blob_lines = split_blob_lines(
            _replace_nul_bytes(active_text, canon, warnings))
        target_lines = (() if diff_span is None else
                        (diff_span.sorted_pre_removed_lines
                         if is_del or post_text is None else
                         (diff_span.sorted_post_added_lines
                          or diff_span.sorted_pre_removed_lines)))
        windows = _merge_line_windows(target_lines, len(blob_lines), radius)
        role_lbl = "pre-image" if (is_del
                                   or post_text is None) else "post-image"
        for lo, hi in windows:
            numbered = "\n".join(f"{ln:>5}: {blob_lines[ln - 1]}"
                                 for ln in range(lo, hi + 1))
            sections.append(
                f"### {canon} ({role_lbl} lines {lo}-{hi})\n{numbered}")

    companions: dict[str, str] = {}
    paired: tuple[str, str] | None = None
    if canon.endswith(_C_FAMILY_SOURCE_EXTS) and not is_del:
        paired = _read_companion_header(commit_file_provider, clean_sha, canon,
                                        max_blob_bytes, warnings)
    if paired is not None:
        sib, hdr = paired
        hdr_lines = split_blob_lines(_replace_nul_bytes(hdr, sib, warnings))
        shown = hdr_lines[:MAX_COMPANION_HEADER_LINES]
        companions[sib] = "\n".join(shown)
        sections.append(
            f"### Paired Header `{sib}` (first {len(shown)} lines)\n" +
            "\n".join(f"{i:>5}: {line}" for i, line in enumerate(shown, 1)))

    excerpt = "\n\n".join(sections)
    truncated = len(excerpt) > max_chars
    if truncated:
        marker = "\n... [truncated]"
        excerpt = excerpt[:max(0, max_chars - len(marker))] + marker
    return EnclosingFileContext(
        file_path=canon,
        old_path=eff_old if eff_old and eff_old != canon else None,
        is_file_deletion=is_del,
        pre_blob_text=pre_text,
        post_blob_text=post_text,
        line_windows=windows,
        excerpt=excerpt,
        companion_headers=companions,
        truncated=truncated,
        hydration_warnings=tuple(warnings),
    )


def _reject_verdict(
    file_path: str,
    audit_kind: Stage2AuditKind,
    fail_code: str,
    reason: str,
) -> Stage2AuditVerdict:
    return Stage2AuditVerdict(
        file_path=file_path,
        verdict="reject_exemption",
        reason=reason,
        approved=False,
        audit_kind=audit_kind,
        fail_closed_reason=fail_code,
        schema_valid=False,
    )


def _match_entry_path(raw_file: object, target: str) -> bool:
    if not isinstance(raw_file, str) or not raw_file.strip():
        return False
    try:
        return normalize_relative_path(raw_file.strip(),
                                       label="file") == target
    except ValueError:
        return False


def parse_stage2_audit_response(
    file_path: str,
    raw_response: object,
    *,
    audit_kind: Stage2AuditKind = "ring2_exemption",
) -> Stage2AuditVerdict:
    """Parses Stage-2 `ExemptionVerifier` output fail-closed."""
    target = normalize_relative_path(file_path, label="file_path")
    kind = normalize_audit_kind(audit_kind, label="audit_kind")
    if raw_response is None:
        return _reject_verdict(
            target,
            kind,
            "STAGE2_RESPONSE_MISSING",
            "Stage-2 verifier returned None; failing closed to "
            "reject_exemption.",
        )
    if isinstance(raw_response, Stage2AuditVerdict):
        if raw_response.file_path != target:
            return _reject_verdict(
                target,
                kind,
                "STAGE2_FILE_MISMATCH",
                f"Stage-2 verdict targets {raw_response.file_path!r}, "
                f"expected {target!r}.",
            )
        if raw_response.audit_kind != kind:
            return _reject_verdict(
                target,
                kind,
                "STAGE2_AUDIT_KIND_MISMATCH",
                f"Stage-2 verdict audit_kind {raw_response.audit_kind!r} != "
                f"expected {kind!r}.",
            )
        return raw_response
    if not isinstance(raw_response, Mapping):
        return _reject_verdict(
            target,
            kind,
            "STAGE2_RESPONSE_INVALID_TYPE",
            f"Expected mapping or Stage2AuditVerdict, got "
            f"{type(raw_response).__name__}.",
        )
    keys = set(raw_response.keys())
    if "exemption_decisions" in raw_response:
        extra = sorted(keys - _ALLOWED_ENVELOPE_KEYS)
        if extra:
            return _reject_verdict(
                target,
                kind,
                "STAGE2_SCHEMA_EXTRA_KEYS",
                f"Unexpected envelope key(s) {extra!r} in Stage-2 output.",
            )
        items = raw_response["exemption_decisions"]
        if not isinstance(items, Sequence) or isinstance(
                items, (str, bytes, bytearray)):
            return _reject_verdict(
                target,
                kind,
                "STAGE2_MALFORMED_DECISIONS",
                "'exemption_decisions' must be a list of verdict objects.",
            )
    elif "verdict" in raw_response:
        items = [raw_response]
    else:
        return _reject_verdict(
            target,
            kind,
            "STAGE2_MISSING_DECISIONS",
            "Stage-2 payload missing 'exemption_decisions' key.",
        )

    matched: list[Mapping[str, Any]] = []
    for entry in items:
        if not isinstance(entry, Mapping):
            return _reject_verdict(
                target,
                kind,
                "STAGE2_MALFORMED_ITEM",
                "Non-object item inside Stage-2 exemption_decisions.",
            )
        if not _match_entry_path(entry.get("file"), target):
            continue
        extra_item = sorted(set(entry.keys()) - _ALLOWED_ITEM_KEYS)
        if extra_item:
            return _reject_verdict(
                target,
                kind,
                "STAGE2_ITEM_EXTRA_KEYS",
                f"Unexpected item key(s) {extra_item!r} for {target!r}.",
            )
        matched.append(entry)

    if not matched:
        return _reject_verdict(
            target,
            kind,
            "STAGE2_ENTRY_OMITTED",
            f"Stage-2 output omitted a decision for {target!r}; "
            "failing closed.",
        )

    approved_reason = ""
    for item in matched:
        verdict = item.get("verdict")
        reason = item.get("reason")
        if verdict not in ("approve_exemption", "reject_exemption"):
            return _reject_verdict(
                target,
                kind,
                "STAGE2_INVALID_VERDICT",
                f"Invalid Stage-2 verdict {verdict!r} for {target!r}.",
            )
        if not isinstance(reason, str) or not reason.strip():
            return _reject_verdict(
                target,
                kind,
                "STAGE2_EMPTY_REASON",
                f"Stage-2 decision for {target!r} requires non-empty reason.",
            )
        try:
            clean_reason = validate_text_no_nul(reason, label="reason").strip()
        except ValueError as exc:
            return _reject_verdict(
                target,
                kind,
                "STAGE2_INVALID_REASON",
                f"Stage-2 reason for {target!r} is invalid: {exc}",
            )
        if verdict == "reject_exemption":
            return Stage2AuditVerdict(
                file_path=target,
                verdict="reject_exemption",
                reason=clean_reason,
                approved=False,
                audit_kind=kind,
                fail_closed_reason="",
                schema_valid=True,
            )
        approved_reason = clean_reason

    return Stage2AuditVerdict(
        file_path=target,
        verdict="approve_exemption",
        reason=approved_reason,
        approved=True,
        audit_kind=kind,
        fail_closed_reason="",
        schema_valid=True,
    )


__all__ = [
    "build_enclosing_file_context",
    "parse_stage2_audit_response",
]
