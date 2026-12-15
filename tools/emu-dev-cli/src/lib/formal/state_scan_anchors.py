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
"""Pure zero-I/O `StateAnchorChecker`-backed anchor loader and verifier."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
)
from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import (
    AnchorImageRole,
    FormalGateError,
    UNSET,
    VALID_IMAGE_ROLES,
    normalize_path_map,
    normalize_relative_path,
    require_int,
    split_blob_lines,
)
from lib.formal.anchor_text_verifier import contains_symbol_token
from lib.formal.coverage_map_types import FileCoverageDisposition
from lib.formal.state_scan_primitives import (
    compute_span_sha256,
    compute_text_sha256,
)
from lib.formal.state_scan_results import StateScanViolation
from lib.formal.state_scan_types import StateScanAnchorRef

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)


def validate_text_map(
    raw: Mapping[str, str | None] | None,
    *,
    label: str,
) -> dict[str, str | None] | None:
    """Normalizes snapshot mapping keys and verifies values are `str | None`."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(
            f"Invalid {label}: expected mapping of path -> str | None, "
            f"got {type(raw).__name__}.")
    norm = normalize_path_map(raw, label=label)
    for k, v in norm.items():
        if v is not None and not isinstance(v, str):
            raise ValueError(f"Invalid {label}[{k!r}]: expected str or None, "
                             f"got {type(v).__name__}.")
    return norm


def _require_image_role(role: object) -> AnchorImageRole:
    if not isinstance(role, str) or role not in VALID_IMAGE_ROLES:
        raise ValueError(
            f"Invalid image_role={role!r}: expected 'pre' or 'post'.")
    return role  # type: ignore[return-value]


class SnapshotTextLoader:
    """Read-through text resolver over snapshot maps or `CommitFileProvider`."""

    def __init__(
        self,
        *,
        file_texts: Mapping[str, str | None] | None,
        pre_texts: Mapping[str, str | None] | None,
        commit_provider: CommitFileProvider | None,
        commit_sha: str | None,
        max_blob_bytes: int,
    ) -> None:
        if commit_provider is not None and (not isinstance(commit_sha, str) or
                                            not commit_sha.strip()):
            raise FormalGateError(
                "commit_provider was supplied without a non-empty commit_sha.",
                error_code="MISSING_COMMIT_SHA",
                remediation="Pass commit_sha alongside commit_provider.",
            )
        self._max_bytes = require_int(max_blob_bytes,
                                      label="max_blob_bytes",
                                      minimum=1)
        self._post = validate_text_map(file_texts, label="file_texts")
        self._pre = validate_text_map(pre_texts, label="pre_texts")
        self._provider = commit_provider
        self._sha = commit_sha.strip() if isinstance(commit_sha, str) else None
        self._cache: dict[tuple[str, str], str | None] = {}

    def has_source(self, role: AnchorImageRole) -> bool:
        """Returns True if a text lookup source is configured for `role`."""
        clean_role = _require_image_role(role)
        if self._provider is not None:
            return True
        return (self._pre is not None) if clean_role == "pre" else (self._post
                                                                    is not None)

    def any_source(self) -> bool:
        """Returns True if any snapshot text map or provider is active."""
        return (self._provider is not None or self._post is not None or
                self._pre is not None)

    def load(self, role: AnchorImageRole, path: str) -> str | None:
        """Loads and caches UTF-8 text for `(role, path)`, or `None`."""
        clean_role = _require_image_role(role)
        norm = normalize_relative_path(path, label="blob_path")
        key = (clean_role, norm)
        if key in self._cache:
            return self._cache[key]
        mapping = self._pre if clean_role == "pre" else self._post
        if mapping is not None and (norm in mapping or self._provider is None):
            val = mapping.get(norm)
            self._cache[key] = val
            return val
        if self._provider is None or self._sha is None:
            param = "pre_texts" if clean_role == "pre" else "file_texts"
            raise FormalGateError(
                f"No text source configured for {clean_role}-image {norm!r}.",
                error_code="MISSING_TEXT_SOURCE",
                remediation=f"Supply {param} or a commit_provider.",
            )
        try:
            val = (self._provider.read_pre_image(
                self._sha, norm, max_bytes=self._max_bytes)
                   if clean_role == "pre" else self._provider.read_post_image(
                       self._sha, norm, max_bytes=self._max_bytes))
        except CommitFileProviderError as exc:
            raise FormalGateError(
                f"Failed to read {clean_role}-image {norm!r} at {self._sha}: "
                f"{exc}",
                error_code=exc.error_code,
                remediation=exc.remediation,
                cause=exc,
            ) from exc
        self._cache[key] = val
        return val


def check_digest_and_snippet(
    ref: StateScanAnchorRef,
    blob_text: str,
    *,
    entry_id: str,
    package_id: str,
    violations: list[StateScanViolation],
) -> bool:
    """Checks SHA-256 and snippet parity; returns True iff all match."""
    ok = True
    if ref.expected_file_sha256:
        actual = compute_text_sha256(blob_text)
        if actual != ref.expected_file_sha256:
            ok = False
            violations.append(
                StateScanViolation(
                    code="ANCHOR_SHA_MISMATCH",
                    message=(f"File SHA-256 mismatch for {ref.file_path!r}: "
                             f"expected {ref.expected_file_sha256[:12]}..., "
                             f"got {actual[:12]}..."),
                    remediation="Re-anchor against current snapshot text.",
                    file_path=ref.file_path,
                    package_id=package_id,
                    entry_id=entry_id,
                    line=ref.start_line,
                    details={
                        "expected_sha256": ref.expected_file_sha256,
                        "actual_sha256": actual,
                    },
                ))
    if (ref.expected_span_sha256 and ref.start_line is not None and
            ref.end_line is not None):
        span_sha = compute_span_sha256(blob_text, ref.start_line, ref.end_line)
        if span_sha != ref.expected_span_sha256:
            ok = False
            violations.append(
                StateScanViolation(
                    code="ANCHOR_SPAN_SHA_MISMATCH",
                    message=(f"Span SHA-256 mismatch for {ref.format_ref()!r}: "
                             f"expected {ref.expected_span_sha256[:12]}..., "
                             f"got {span_sha[:12]}..."),
                    remediation="Refresh span bounds or digest after edit.",
                    file_path=ref.file_path,
                    package_id=package_id,
                    entry_id=entry_id,
                    line=ref.start_line,
                    details={
                        "expected_span_sha256": ref.expected_span_sha256,
                        "actual_span_sha256": span_sha,
                    },
                ))
    if ref.expected_snippet:
        if ref.start_line is not None and ref.end_line is not None:
            lines = split_blob_lines(blob_text)
            window = "\n".join(lines[ref.start_line - 1:ref.end_line])
        else:
            window = blob_text.replace("\r\n", "\n")
        if ref.expected_snippet not in window:
            ok = False
            violations.append(
                StateScanViolation(
                    code="ANCHOR_SNIPPET_MISMATCH",
                    message=f"Expected snippet missing in "
                    f"{ref.format_ref()!r}.",
                    remediation="Update anchor lines or expected_snippet.",
                    file_path=ref.file_path,
                    package_id=package_id,
                    entry_id=entry_id,
                    line=ref.start_line,
                ))
    return ok


def verify_anchor_ref(
    ref: StateScanAnchorRef,
    *,
    loader: SnapshotTextLoader,
    entry_id: str,
    package_id: str,
    verify_symbol_tokens: bool,
    require_anchor_text_source: bool,
    fail_on_unverified_checksum: bool,
    max_blob_bytes: int,
    violations: list[StateScanViolation],
    checked_files: set[str],
    symbol_checker: StateAnchorChecker | None = None,
    bounds_checker: StateAnchorChecker | None = None,
) -> int:
    """Checks one anchor via `StateAnchorChecker`; returns 1 if verified.

    Line-bound anchors delegate missing-file (`ANCHOR_FILE_MISSING`), bounds
    (`ANCHOR_OUT_OF_BOUNDS`), and symbol (`ANCHOR_SYMBOL_NOT_FOUND`) checks to
    `StateAnchorChecker`. File-only references emit `UNRESOLVED_COMPONENT_PATH`
    when absent, matching `gpstack`'s `check-state-scan` report contract.
    """
    checked_files.add(ref.file_path)
    has_digest = bool(ref.expected_file_sha256 or ref.expected_span_sha256 or
                      ref.expected_snippet)
    if not loader.has_source(ref.image_role):
        needs_src = (require_anchor_text_source or loader.any_source() or
                     (has_digest and fail_on_unverified_checksum))
        if needs_src:
            violations.append(
                StateScanViolation(
                    code="ANCHOR_TEXT_SOURCE_MISSING",
                    message=(f"No {ref.image_role}-image text source for "
                             f"{ref.format_ref()!r}."),
                    remediation="Pass file_texts/pre_texts or commit_provider.",
                    file_path=ref.file_path,
                    package_id=package_id,
                    entry_id=entry_id,
                    line=ref.start_line,
                ))
        return 0
    blob = loader.load(ref.image_role, ref.file_path)
    if ref.start_line is not None and ref.end_line is not None:
        use_sym = bool(ref.symbol_name and verify_symbol_tokens)
        sym_anchor = ref.to_symbol_anchor(
            fallback_symbol=entry_id or ref.file_path,
            anchor_id=f"{entry_id}:{ref.format_ref()}",
        )
        checker = ((symbol_checker or StateAnchorChecker(
            verify_symbol_tokens=True, max_blob_bytes=max_blob_bytes))
                   if use_sym else
                   (bounds_checker or
                    StateAnchorChecker(verify_symbol_tokens=False,
                                       max_blob_bytes=max_blob_bytes)))
        disp = FileCoverageDisposition(
            file_path=ref.file_path,
            disposition_kind="anchored_proof",
            proof_mode="state_transition_proof",
            anchors=(sym_anchor,),
        )
        res = checker.check_file_disposition(
            disp,
            pre_text=blob if ref.image_role == "pre" else UNSET,
            post_text=blob if ref.image_role == "post" else UNSET,
        )
        if not res.passed or blob is None:
            for av in res.violations:
                violations.append(
                    StateScanViolation(
                        code=av.code,
                        message=av.message,
                        remediation=av.remediation,
                        file_path=av.file_path,
                        package_id=package_id,
                        entry_id=entry_id,
                        line=ref.start_line,
                        details=av.details,
                    ))
            return 0
        return 1 if check_digest_and_snippet(
            ref,
            blob,
            entry_id=entry_id,
            package_id=package_id,
            violations=violations,
        ) else 0
    if blob is None:
        violations.append(
            StateScanViolation(
                code="UNRESOLVED_COMPONENT_PATH",
                message=(f"{ref.image_role}-image file {ref.file_path!r} does "
                         "not exist in snapshot."),
                remediation=f"Ensure {ref.file_path!r} exists in snapshot.",
                file_path=ref.file_path,
                package_id=package_id,
                entry_id=entry_id,
            ))
        return 0
    if ref.symbol_name and verify_symbol_tokens:
        if not contains_symbol_token(blob, ref.symbol_name):
            violations.append(
                StateScanViolation(
                    code="ANCHOR_SYMBOL_NOT_FOUND",
                    message=(f"Symbol {ref.symbol_name!r} not found in "
                             f"{ref.file_path!r}."),
                    remediation="Update symbol_name or anchor file path.",
                    file_path=ref.file_path,
                    package_id=package_id,
                    entry_id=entry_id,
                ))
            return 0
    return 1 if check_digest_and_snippet(
        ref,
        blob,
        entry_id=entry_id,
        package_id=package_id,
        violations=violations,
    ) else 0


__all__ = [
    "SnapshotTextLoader",
    "check_digest_and_snippet",
    "validate_text_map",
    "verify_anchor_ref",
]
