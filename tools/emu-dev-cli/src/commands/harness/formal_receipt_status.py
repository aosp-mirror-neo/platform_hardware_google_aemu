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
"""Bounded, symlink-safe loader for commit-bound `formal_proof_receipt.json`."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import stat
from typing import Any

_LOGGER = logging.getLogger(__name__)

FORMAL_PROOF_RECEIPT_FILENAME: str = "formal_proof_receipt.json"
MAX_FORMAL_RECEIPT_BYTES: int = 256 * 1024
MAX_REASON_CHARS: int = 300
MAX_SURFACE_PATHS: int = 20
PASSING_VERIFIED_MODES: frozenset[str] = frozenset({
    "state_transition_proof",
    "equivalence_proof",
    "verified",
    "not_state_mutating",
    "stateless_fast_skip",
})
FAILED_VERIFIED_MODES: frozenset[str] = frozenset({
    "failed_counterexample",
    "rejected",
})
DEGRADED_VERIFIED_MODES: frozenset[str] = frozenset({
    "inconclusive_boundary",
    "advisory_unverified",
})
_FAILED_STATUS_VALUES: frozenset[str] = frozenset({
    "failed",
    "rejected",
    "failed_counterexample",
})
_HEX_REVISION_RE: re.Pattern[str] = re.compile(r"^[0-9a-fA-F]{7,64}$", re.ASCII)
_FILE_KIND_LABELS: dict[int, str] = {
    stat.S_IFDIR: "directory",
    stat.S_IFIFO: "fifo",
    stat.S_IFLNK: "symlink",
    stat.S_IFCHR: "char_device",
    stat.S_IFBLK: "block_device",
    stat.S_IFSOCK: "socket",
}


def is_hex_revision_slug(raw_revision: str) -> bool:
    """Returns True when `raw_revision` is a strict hex commit SHA or patch-id."""
    return bool(_HEX_REVISION_RE.fullmatch((raw_revision or "").strip()))


def has_usable_revision_slug(raw_revision: str) -> bool:
    """Returns True if `raw_revision` is a safe single-segment revision slug."""
    stripped = (raw_revision or "").strip()
    if (not stripped or ".." in stripped or "/" in stripped or
            "\\" in stripped or "_" in stripped or "\x00" in stripped):
        return False
    return any(ch.isalnum() for ch in stripped)


def _resolve_contained_dir(candidate: Path, resolved_root: Path) -> Path | None:
    """Resolves `candidate` once when it is a non-symlink dir strictly inside root."""
    try:
        if candidate.is_symlink() or not candidate.is_dir():
            return None
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        return None
    return resolved


def is_contained_dir(candidate: Path, resolved_root: Path) -> bool:
    """Returns True when `candidate` is a non-symlink dir strictly inside root."""
    return _resolve_contained_dir(candidate, resolved_root) is not None


def _read_bounded_contained_json(
    receipt_path: Path,
    resolved_dir: Path,
    resolved_root: Path,
) -> dict[str, Any] | None:
    """Reads a non-symlink regular JSON dict bounded to `MAX_FORMAL_RECEIPT_BYTES`."""
    try:
        if receipt_path.is_symlink():
            _LOGGER.warning("Ignoring symlinked formal proof receipt at %s",
                            receipt_path)
            return None
        if not receipt_path.exists():
            return None
        resolved = receipt_path.resolve(strict=True)
    except OSError as exc:
        _LOGGER.debug("Unable to inspect formal proof receipt %s: %s",
                      receipt_path, exc)
        return None

    if not (resolved.is_relative_to(resolved_dir) and
            resolved.is_relative_to(resolved_root)):
        _LOGGER.warning(
            "Ignoring formal proof receipt escaping root containment: %s",
            receipt_path,
        )
        return None

    open_flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                  getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        fd = os.open(receipt_path, open_flags)
    except OSError as exc:
        _LOGGER.warning("Failed to open formal proof receipt %s: %s",
                        receipt_path, exc)
        return None

    fd_owned = True
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            file_type = stat.S_IFMT(mode)
            _LOGGER.warning(
                "Ignoring non-regular formal proof receipt %s: got %s "
                "(mode %s), expected regular file",
                receipt_path,
                _FILE_KIND_LABELS.get(file_type, "non-regular"),
                oct(file_type),
            )
            return None
        stream = os.fdopen(fd, "rb")
        fd_owned = False
        with stream:
            raw_bytes = stream.read(MAX_FORMAL_RECEIPT_BYTES + 1)
    except OSError as exc:
        _LOGGER.warning("Failed to read formal proof receipt %s: %s",
                        receipt_path, exc)
        return None
    finally:
        if fd_owned:
            os.close(fd)

    if len(raw_bytes) > MAX_FORMAL_RECEIPT_BYTES:
        _LOGGER.warning(
            "Ignoring oversized formal proof receipt %s (> %d bytes)",
            receipt_path,
            MAX_FORMAL_RECEIPT_BYTES,
        )
        return None

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        _LOGGER.warning("Ignoring malformed formal proof receipt %s: %s",
                        receipt_path, exc)
        return None
    if not isinstance(parsed, dict):
        _LOGGER.warning(
            "Ignoring non-object formal proof receipt %s: got %s, "
            "expected JSON object",
            receipt_path,
            type(parsed).__name__,
        )
        return None
    return parsed


def _optional_str(raw: dict[str, Any], key: str, max_len: int = 256) -> str:
    value = raw.get(key)
    return value.strip()[:max_len] if isinstance(value, str) else ""


def receipt_matches_revision(
    raw_receipt: dict[str, Any],
    current_revision: str,
) -> bool:
    """Returns True strictly when `commit_sha` or `patch_id` equals revision."""
    target = (current_revision or "").strip().lower()
    if not target:
        return False
    commit_sha = _optional_str(raw_receipt, "commit_sha").lower()
    patch_id = _optional_str(raw_receipt, "patch_id").lower()
    return target in {val for val in (commit_sha, patch_id) if val}


def _extract_surface_paths(raw: dict[str, Any]) -> list[str]:
    """Returns bounded verifier surface paths, supporting canonical receipts."""
    for key in ("verifier_surface_paths", "verifier_self_modified_files"):
        raw_paths = raw.get(key)
        if not isinstance(raw_paths, list):
            continue
        cleaned = [
            p.strip()
            for p in raw_paths
            if isinstance(p, str) and p.strip()
        ][:MAX_SURFACE_PATHS]
        if cleaned:
            return cleaned
    return []


def _parse_blocking_finding_count(raw: dict[str, Any]) -> tuple[int, bool]:
    """Returns `(count, is_invalid)` for canonical `blocking_finding_count`."""
    raw_count = raw.get("blocking_finding_count")
    if raw_count is None:
        return 0, False
    if isinstance(raw_count, int) and not isinstance(raw_count, bool):
        if raw_count < 0:
            return 0, True
        return raw_count, False
    return 0, True


def normalize_formal_proof_receipt(raw: dict[str, Any]) -> dict[str, Any]:
    """Extracts display-only UI metadata from a revision-matched receipt dict.

    Does not perform soundness validation. Precedence: `failed` wins over
    `degraded`; degraded or unknown modes, `would_block_under_enforce`, or a
    positive/invalid `blocking_finding_count` set `degraded=True`.
    """
    verified_mode = _optional_str(raw, "verified_mode", max_len=64).lower()
    status_val = _optional_str(raw, "status", max_len=64).lower()
    would_block = raw.get("would_block_under_enforce") is True
    degraded_flag = raw.get("degraded") is True
    failed_flag = raw.get("failed") is True
    blocking_count, invalid_blocking = _parse_blocking_finding_count(raw)
    has_blocking = blocking_count > 0 or invalid_blocking
    is_failed = (failed_flag or verified_mode in FAILED_VERIFIED_MODES or
                 status_val in _FAILED_STATUS_VALUES)
    is_passing_mode = verified_mode in PASSING_VERIFIED_MODES
    is_degraded = (not is_failed and
                   (verified_mode in DEGRADED_VERIFIED_MODES or
                    status_val == "degraded" or degraded_flag or would_block or
                    has_blocking or not is_passing_mode))
    reason = ""
    for key in ("degraded_reason", "reason", "boundary_reason",
                "invalidation_reason"):
        reason = _optional_str(raw, key, max_len=MAX_REASON_CHARS)
        if reason:
            break
    if not reason and blocking_count > 0:
        reason = f"{blocking_count} blocking finding(s)"
    elif not reason and invalid_blocking:
        reason = "Invalid blocking_finding_count in receipt"
    banner = _optional_str(raw, "banner", max_len=360)
    if is_failed and not banner:
        banner = (f"[Formal State Gate: FAILED - {reason}]"
                  if reason else "[Formal State Gate: FAILED]")
    elif is_degraded and not banner:
        banner = (f"[Formal State Gate: DEGRADED - {reason}]"
                  if reason else "[Formal State Gate: DEGRADED]")
    surface_paths = _extract_surface_paths(raw)
    surface_modified = (raw.get("verifier_surface_modified") is True or
                        bool(surface_paths))
    return {
        "verified_mode": verified_mode,
        "status": status_val,
        "commit_sha": _optional_str(raw, "commit_sha", max_len=128),
        "patch_id": _optional_str(raw, "patch_id", max_len=128),
        "would_block_under_enforce": would_block,
        "blocking_finding_count": blocking_count,
        "failed": is_failed,
        "degraded": is_degraded,
        "degraded_reason": reason,
        "banner": banner,
        "verifier_surface_modified": surface_modified,
        "verifier_surface_paths": surface_paths,
        "engine": _optional_str(raw, "engine", max_len=64),
        "recorded_at": _optional_str(raw, "recorded_at", max_len=64),
    }


def load_matching_formal_proof_receipt(
    swarm_dir: Path,
    cache_root: Path,
    current_revision: str,
    *,
    fallback_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Loads `formal_proof_receipt.json` strictly when it matches `current_revision`."""
    rev = (current_revision or "").strip()
    if not rev:
        return None
    try:
        resolved_root = cache_root.resolve(strict=True)
    except OSError:
        return None

    candidates: list[Path] = [swarm_dir]
    if fallback_dir is not None and fallback_dir != swarm_dir:
        candidates.append(fallback_dir)

    for cand_dir in candidates:
        resolved_dir = _resolve_contained_dir(cand_dir, resolved_root)
        if resolved_dir is None:
            continue
        raw = _read_bounded_contained_json(
            cand_dir / FORMAL_PROOF_RECEIPT_FILENAME,
            resolved_dir,
            resolved_root,
        )
        if raw is None:
            continue
        if not receipt_matches_revision(raw, rev):
            actual_sha = _optional_str(raw, "commit_sha", max_len=64)
            actual_patch = _optional_str(raw, "patch_id", max_len=64)
            _LOGGER.debug(
                "Skipping stale formal proof receipt in %s: revision mismatch "
                "(commit_sha=%r, patch_id=%r, expected=%r)",
                cand_dir,
                actual_sha or None,
                actual_patch or None,
                rev[:64],
            )
            continue
        return normalize_formal_proof_receipt(raw)
    return None


def attach_formal_receipt_fields(
    status_doc: dict[str, Any],
    receipt: dict[str, Any] | None,
) -> dict[str, Any]:
    """Returns a copy of `status_doc` hydrated with matching receipt fields."""
    if receipt is None:
        return status_doc
    return {
        **status_doc,
        "formal_proof_receipt": receipt,
        "verified_mode": receipt["verified_mode"],
        "would_block_under_enforce": receipt["would_block_under_enforce"],
        "formal_gate_failed": bool(receipt.get("failed", False)),
        "formal_gate_degraded": receipt["degraded"],
        "formal_gate_banner": receipt["banner"],
        "formal_gate_reason": receipt["degraded_reason"],
    }


def build_receipt_only_swarm_status(
    cl_id: str,
    current_revision: str,
    receipt: dict[str, Any],
    *,
    has_review_payload: bool = False,
) -> dict[str, Any]:
    """Builds a lightweight status payload when only a matching receipt exists."""
    base: dict[str, Any] = {
        "state": "formal_receipt",
        "phase": "formal_receipt",
        "target_id": cl_id,
        "current_revision": current_revision.strip(),
        "total_specialists": 0,
        "completed_specialists": 0,
        "total_findings": 0,
        "findings": [],
        "agents": [],
        "has_review_payload": has_review_payload,
    }
    return attach_formal_receipt_fields(base, receipt)


__all__ = [
    "DEGRADED_VERIFIED_MODES",
    "FAILED_VERIFIED_MODES",
    "FORMAL_PROOF_RECEIPT_FILENAME",
    "MAX_FORMAL_RECEIPT_BYTES",
    "PASSING_VERIFIED_MODES",
    "attach_formal_receipt_fields",
    "build_receipt_only_swarm_status",
    "has_usable_revision_slug",
    "is_contained_dir",
    "is_hex_revision_slug",
    "load_matching_formal_proof_receipt",
    "normalize_formal_proof_receipt",
    "receipt_matches_revision",
]
