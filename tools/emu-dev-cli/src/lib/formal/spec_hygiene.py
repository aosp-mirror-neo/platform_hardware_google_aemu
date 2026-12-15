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
"""Pure zero-I/O commit-diff formal spec hygiene and manifest screening."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, NamedTuple, Protocol, TypeVar

from lib.commit_file_provider import (
    CommitFileProviderError,
    TreeDiffEntry,
)
from lib.formal.anchor_primitives import require_nonempty_str
from lib.formal.anchors import FormalGateError, normalize_relative_path
from lib.formal.manifest_monotonic import (
    VERIFICATION_MANIFEST_PATH,
    manifest_registered_paths,
    merge_monotonic_manifests,
    parse_manifest_json,
)
from lib.formal.spec_diff_scanner import (
    ALLOWED_REGULAR_MODES,
    BlobTextReader,
    ManifestModeIssue,
    ScannedFormalEntry,
    scan_formal_diffs,
)

__PURE_ZERO_IO__: Final[bool] = True

_T = TypeVar("_T")

_MANIFEST_FALLBACK_PATHS: Final[tuple[str, ...]] = (
    VERIFICATION_MANIFEST_PATH,
    f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}",
    f"hardware/google/aemu/{VERIFICATION_MANIFEST_PATH}",
    f"hardware/google/aemu/tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}",
)


class FormalHygieneProvider(BlobTextReader, Protocol):
    """Minimal tree-diff and blob-read contract for `check_formal_spec_hygiene`."""

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        ...


class FormalHygieneViolation(NamedTuple):
    """Structured hygiene violation with path, message, and remediation."""

    path: str
    message: str
    remediation: str = ""


@dataclass(frozen=True)
class FormalSpecHygieneResult:
    """Structured outcome from `check_formal_spec_hygiene`.

    `violation_details` stores `FormalHygieneViolation(path, message, remediation)`
    entries; `violations` projects the message strings for text-only callers.
    """

    ok: bool
    stray_spec_paths: tuple[str, ...] = ()
    merged_manifest: Mapping[str, Any] | None = None
    violation_details: tuple[FormalHygieneViolation, ...] = ()
    resolved_manifest_path: str = VERIFICATION_MANIFEST_PATH

    @property
    def violations(self) -> tuple[str, ...]:
        """Returns violation message strings derived from `violation_details`."""
        return tuple(v.message for v in self.violation_details)


def _capture_gate_call(
    fn: Callable[[], _T],
    violations: list[FormalHygieneViolation],
    *,
    path: str,
    remediation: str = "",
) -> tuple[_T | None, bool]:
    """Executes `fn`, recording `CommitFileProviderError`/`FormalGateError`/`ValueError`."""
    try:
        return fn(), True
    except (CommitFileProviderError, FormalGateError, ValueError) as exc:
        msg = getattr(exc, "message", str(exc))
        fix = getattr(exc, "remediation", None) or remediation
        violations.append(FormalHygieneViolation(path, msg, fix))
        return None, False


def _read_manifest_blob(
    provider: FormalHygieneProvider,
    sha: str,
    candidates: Sequence[str],
) -> tuple[str | None, str, str | None]:
    found: list[tuple[str, str]] = []
    for cand in candidates:
        text = provider.read_blob_text(sha, cand, encoding_errors="strict")
        if text is not None:
            found.append((cand, text))
    if len(found) > 1:
        paths = [cand for cand, _ in found]
        raise FormalGateError(
            f"Multiple verification manifests coexist in {sha!r}: {paths}.",
            error_code="MULTIPLE_VERIFICATION_MANIFESTS",
            remediation=(
                "Keep a single verification_manifest.json in the repository "
                "and remove duplicate manifest files."),
        )
    if not found:
        return None, "", None
    cand, text = found[0]
    prefix = (cand[:-len(VERIFICATION_MANIFEST_PATH)]
              if cand.endswith(VERIFICATION_MANIFEST_PATH) else "")
    return text, prefix, cand


class _ManifestSide(NamedTuple):
    obj: Mapping[str, Any] | None
    path: str | None
    prefix: str
    ok: bool


class _MergedManifestResult(NamedTuple):
    commit_obj: Mapping[str, Any] | None
    expected_reg_paths: Mapping[str, str]
    expected_full_paths: frozenset[str]
    merged_manifest: Mapping[str, Any] | None
    resolved_manifest_path: str
    violations: list[FormalHygieneViolation]


def _load_manifest_side(
    provider: FormalHygieneProvider,
    sha: str,
    label: str,
    manifest_cands: Sequence[str],
    violations: list[FormalHygieneViolation],
    *,
    skip_read: bool = False,
) -> _ManifestSide:
    if skip_read:
        return _ManifestSide(None, None, "", False)
    default_mf = manifest_cands[0]
    read_res, read_ok = _capture_gate_call(
        lambda: _read_manifest_blob(provider, sha, manifest_cands),
        violations,
        path=default_mf,
        remediation=(
            f"Ensure {default_mf!r} is valid UTF-8 JSON within size limits."),
    )
    if not read_ok or read_res is None:
        return _ManifestSide(None, None, "", False)
    raw_text, prefix, path = read_res
    mf_path = path or default_mf
    obj, parse_ok = _capture_gate_call(
        lambda: parse_manifest_json(raw_text, label),
        violations,
        path=mf_path,
        remediation=(
            f"Fix JSON syntax in {mf_path!r} so it is a non-empty JSON object."
        ),
    )
    return _ManifestSide(obj, path, prefix, parse_ok)


def _load_and_merge_manifests(
    provider: FormalHygieneProvider,
    base: str,
    tip: str,
    manifest_cands: Sequence[str],
    manifest_mode_issues: Sequence[ManifestModeIssue],
) -> _MergedManifestResult:
    violations: list[FormalHygieneViolation] = [
        FormalHygieneViolation(
            issue.raw_path,
            f"Non-regular file mode {issue.new_mode!r} forbidden for "
            f"verification manifest {issue.raw_path!r}.",
            f"Replace {issue.raw_path!r} with a regular JSON file (mode "
            "100644) instead of a symlink or special file.",
        ) for issue in manifest_mode_issues
    ]
    base_side = _load_manifest_side(
        provider, base, "base", manifest_cands, violations)
    tip_side = _load_manifest_side(
        provider,
        tip,
        "commit",
        manifest_cands,
        violations,
        skip_read=bool(manifest_mode_issues),
    )
    resolved_mf = tip_side.path or base_side.path or manifest_cands[0]
    moved = False
    if (base_side.path is not None and tip_side.path is not None
            and base_side.path != tip_side.path):
        moved = True
        violations.append(
            FormalHygieneViolation(
                tip_side.path,
                f"Verification manifest cannot move from {base_side.path!r} to "
                f"{tip_side.path!r}.",
                f"Restore the verification manifest at {base_side.path!r} "
                f"instead of moving it to {tip_side.path!r}.",
            ))
    reg_paths: set[str] = set()
    schema_ok = tip_side.ok and not moved
    if tip_side.obj is not None:
        tip_mf = tip_side.path or manifest_cands[0]
        parsed_paths, schema_ok = _capture_gate_call(
            lambda: manifest_registered_paths(tip_side.obj),
            violations,
            path=tip_mf,
            remediation=f"Fix invalid obligation fields or paths in {tip_mf!r}.",
        )
        if parsed_paths is not None:
            reg_paths = parsed_paths
    merged: Mapping[str, Any] | None = None
    if (base_side.ok and tip_side.ok and not moved and schema_ok
            and (base_side.obj is not None or tip_side.obj is not None)):
        merged, _ = _capture_gate_call(
            lambda: merge_monotonic_manifests(
                base_side.obj, tip_side.obj, manifest_path=resolved_mf),
            violations,
            path=resolved_mf,
            remediation=(
                f"Keep existing obligations in {resolved_mf!r} at equal or "
                "stronger severity, mode, and checks."),
        )
    expected_reg_paths = {
        reg: normalize_relative_path(f"{tip_side.prefix}{reg}")
        for reg in sorted(reg_paths)
    }
    return _MergedManifestResult(
        commit_obj=tip_side.obj,
        expected_reg_paths=expected_reg_paths,
        expected_full_paths=frozenset(expected_reg_paths.values()),
        merged_manifest=merged,
        resolved_manifest_path=resolved_mf,
        violations=violations,
    )


def _promote_registered_cfg_entries(
    formal_entries: Sequence[ScannedFormalEntry],
    cfg_candidates: Sequence[ScannedFormalEntry],
    expected_full_paths: frozenset[str],
) -> list[ScannedFormalEntry]:
    """Promotes `.cfg` diff entries outside `docs/verification/` when registered."""
    if not cfg_candidates or not expected_full_paths:
        return list(formal_entries)
    promoted = list(formal_entries)
    for cand in cfg_candidates:
        if cand.raw_path in expected_full_paths:
            promoted.append(cand)
    return promoted


def _screen_formal_entries(
    provider: FormalHygieneProvider,
    tip: str,
    resolved_mf: str,
    formal_entries: Sequence[ScannedFormalEntry],
    commit_obj: Mapping[str, Any] | None,
    expected_reg_paths: Mapping[str, str],
    expected_full_paths: frozenset[str],
    violations: list[FormalHygieneViolation],
) -> list[str]:
    stray: list[str] = []
    for item in formal_entries:
        entry = item.entry
        raw_path = item.raw_path
        if item.is_removed or entry.new_path is None:
            if raw_path in expected_full_paths:
                violations.append(
                    FormalHygieneViolation(
                        raw_path,
                        f"Registered formal spec {raw_path!r} cannot be deleted.",
                        f"Restore deleted spec {raw_path!r} registered in {resolved_mf}.",
                    ))
            continue
        is_registered = (
            commit_obj is not None
            and raw_path in expected_full_paths)
        if entry.new_mode not in ALLOWED_REGULAR_MODES:
            violations.append(
                FormalHygieneViolation(
                    raw_path,
                    f"Non-regular file mode {entry.new_mode!r} forbidden for "
                    f"formal spec {raw_path!r}.",
                    f"Replace {raw_path!r} with a regular file (mode 100644) "
                    "instead of a symlink or special file.",
                ))
            if not is_registered:
                stray.append(raw_path)
            continue
        new_path = entry.new_path
        blob, blob_ok = _capture_gate_call(
            lambda p=new_path: provider.read_blob_text(
                tip, p, encoding_errors="strict"),
            violations,
            path=raw_path,
            remediation=f"Ensure formal spec {raw_path!r} is readable UTF-8 text within size limits.",
        )
        if not blob_ok:
            if not is_registered:
                stray.append(raw_path)
            continue
        if blob is None or not blob.strip():
            fix = (f"Populate registered spec {raw_path!r} with non-empty content."
                   if is_registered else
                   f"Populate {raw_path!r} with non-empty content and register "
                   f"it in {resolved_mf}, or remove it.")
            violations.append(
                FormalHygieneViolation(
                    raw_path, f"Empty or 0-byte formal spec {raw_path!r}.", fix))
            stray.append(raw_path)
        elif commit_obj is None:
            violations.append(
                FormalHygieneViolation(
                    raw_path,
                    f"Stray formal spec {raw_path!r} committed without {resolved_mf}.",
                    f"Create {resolved_mf} and register {raw_path!r}, or remove the stray spec.",
                ))
            stray.append(raw_path)
        elif not is_registered:
            violations.append(
                FormalHygieneViolation(
                    raw_path,
                    f"Unregistered formal spec {raw_path!r} absent from {resolved_mf}.",
                    f"Register {raw_path!r} in an obligation in {resolved_mf}, or remove it.",
                ))
            stray.append(raw_path)
    for reg, reg_full in expected_reg_paths.items():
        blob, blob_ok = _capture_gate_call(
            lambda p=reg_full: provider.read_blob_text(
                tip, p, encoding_errors="strict"),
            violations,
            path=reg_full,
            remediation=f"Ensure registered spec {reg_full!r} is readable UTF-8 text.",
        )
        if blob_ok and (blob is None or not blob.strip()):
            violations.append(
                FormalHygieneViolation(
                    reg_full,
                    f"Registered formal spec {reg!r} missing or empty in {tip!r}.",
                    f"Restore non-empty content for {reg_full!r} referenced by {resolved_mf}.",
                ))
    return stray


def check_formal_spec_hygiene(
    commit_file_provider: FormalHygieneProvider,
    base_sha: str,
    commit_sha: str,
    *,
    raise_on_error: bool = False,
) -> FormalSpecHygieneResult:
    """Screens stray/0-byte formal specs and enforces monotonic manifests."""
    base = require_nonempty_str(base_sha, label="base_sha")
    tip = require_nonempty_str(commit_sha, label="commit_sha")
    scanned = scan_formal_diffs(
        commit_file_provider.diff_trees(base, tip),
        commit_file_provider,
        base,
        tip,
    )
    if (not scanned.formal_entries and not scanned.manifest_cands
            and not scanned.cfg_candidates):
        return FormalSpecHygieneResult(ok=True)
    manifest_cands = list(scanned.manifest_cands)
    for fallback in _MANIFEST_FALLBACK_PATHS:
        if fallback not in manifest_cands:
            manifest_cands.append(fallback)
    manifest_state = _load_and_merge_manifests(
        commit_file_provider,
        base,
        tip,
        manifest_cands,
        scanned.manifest_mode_issues,
    )
    formal_entries = _promote_registered_cfg_entries(
        scanned.formal_entries,
        scanned.cfg_candidates,
        manifest_state.expected_full_paths,
    )
    stray = _screen_formal_entries(
        commit_file_provider,
        tip,
        manifest_state.resolved_manifest_path,
        formal_entries,
        manifest_state.commit_obj,
        manifest_state.expected_reg_paths,
        manifest_state.expected_full_paths,
        manifest_state.violations,
    )
    if raise_on_error and manifest_state.violations:
        raise FormalGateError(
            "; ".join(v.message for v in manifest_state.violations),
            error_code="FORMAL_SPEC_HYGIENE_ERROR",
        )
    return FormalSpecHygieneResult(
        ok=not manifest_state.violations,
        stray_spec_paths=tuple(sorted(set(stray))),
        merged_manifest=manifest_state.merged_manifest,
        violation_details=tuple(manifest_state.violations),
        resolved_manifest_path=manifest_state.resolved_manifest_path,
    )


__all__ = [
    "FormalHygieneProvider",
    "FormalHygieneViolation",
    "FormalSpecHygieneResult",
    "check_formal_spec_hygiene",
]
