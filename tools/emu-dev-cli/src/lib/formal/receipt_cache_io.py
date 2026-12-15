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
"""Symlink-safe, bounded, atomic disk persistence for formal proof receipts."""

from __future__ import annotations

import errno
import itertools
import os
from pathlib import Path
import stat
import threading
from typing import Final

from lib.formal.anchor_primitives import FormalGateError
from lib.formal.receipt_codec import (
    decode_authoring_receipt_json,
    decode_receipt_json,
    encode_authoring_receipt_json,
    encode_receipt_json,
)
from lib.formal.receipt_primitives import (
    AUTHORING_RECEIPT_SUBDIR,
    DEFAULT_RECEIPT_MAX_BYTES,
    FORMAL_PROOF_RECEIPT_FILENAME,
    HISTORY_SUBDIR,
    sanitize_target_id,
    validate_change_key_slug,
)
from lib.formal.receipt_provenance_types import (
    AuthoringFileProvenance,
    compute_receipt_cache_filename,
)
from lib.formal.receipt_types import AuthoringFileReceipt, FormalProofReceipt

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)

_TMP_SEQ: Final[itertools.count[int]] = itertools.count()
DEFAULT_FILE_MODE: Final[int] = 0o644
_NOFOLLOW_FLAG: Final[int] = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC_FLAG: Final[int] = getattr(os, "O_CLOEXEC", 0)
_NONBLOCK_FLAG: Final[int] = getattr(os, "O_NONBLOCK", 0)
_BINARY_FLAG: Final[int] = getattr(os, "O_BINARY", 0)


def _gate_err(code: str, message: str, remediation: str,
              cause: BaseException | None = None) -> FormalGateError:
    return FormalGateError(message, error_code=code, remediation=remediation,
                           cause=cause)


def _reject_symlink_root(root: Path, label: str) -> None:
    if root.is_symlink():
        raise _gate_err(
            "RECEIPT_SYMLINK_REJECTED",
            f"Refusing symlinked receipt cache root for {label}: {root}",
            "Point cache root at a real directory, not a symlink.",
        )


def _walk_contained_path(
    root: Path,
    rel_parts: tuple[str, ...],
    *,
    create_dir_count: int = 0,
    label: str,
) -> Path:
    """Walks `rel_parts` under `root` in one linear pass without symlinks."""
    if not rel_parts:
        raise _gate_err("INVALID_RECEIPT_PATH",
                        f"Empty relative path under {label}.",
                        "Provide a non-empty receipt path inside the cache.")
    root_resolved = root.resolve(strict=False)
    cur = root
    last_idx = len(rel_parts) - 1
    for idx, part in enumerate(rel_parts):
        if not part or part in (".", "..") or "/" in part or "\\" in part:
            raise _gate_err("INVALID_RECEIPT_PATH",
                            f"Unsafe cache path segment {part!r} for {label}.",
                            "Avoid '..', separators, and empty path segments.")
        cur = cur / part
        if cur.is_symlink():
            raise _gate_err(
                "RECEIPT_SYMLINK_REJECTED",
                f"Refusing symlink inside receipt cache for {label}: {cur}",
                "Remove the symlink inside the receipt cache dir.")
        is_dir_step = idx < create_dir_count
        if (is_dir_step or idx == last_idx) and not cur.resolve(
                strict=False).is_relative_to(root_resolved):
            raise _gate_err(
                "RECEIPT_PATH_ESCAPE",
                f"Path escapes receipt cache root for {label}: {cur}",
                "Store receipts inside the configured cache.")
        if not is_dir_step:
            continue
        if cur.exists() and not cur.is_dir():
            raise _gate_err(
                "INVALID_RECEIPT_PATH",
                f"Expected directory in receipt cache for {label}, "
                f"found non-directory: {cur}",
                "Remove conflicting file in the receipt cache.")
        cur.mkdir(exist_ok=True)
    return cur


def _check_relative_segments(root: Path, rel_parts: tuple[str, ...], *,
                             label: str) -> Path:
    """Walks `rel_parts` under `root`, rejecting traversal or symlinks."""
    return _walk_contained_path(root, rel_parts, label=label)


def ensure_contained_dir(root: Path, rel_dirs: tuple[str, ...], *,
                         label: str) -> Path:
    """Creates intermediate subdirectories under `root`, refusing symlinks."""
    _reject_symlink_root(root, label)
    root.mkdir(parents=True, exist_ok=True)
    if not rel_dirs:
        return root
    return _walk_contained_path(
        root,
        rel_dirs,
        create_dir_count=len(rel_dirs),
        label=label,
    )


def _validate_target_path(
    cache_root: Path,
    target_path: Path,
    *,
    label: str,
    create_parent_dirs: bool = False,
) -> tuple[str, ...]:
    """Extracts and validates relative parts of `target_path` inside root."""
    _reject_symlink_root(cache_root, label)
    try:
        rel = target_path.relative_to(cache_root)
    except ValueError as exc:
        raise _gate_err(
            "RECEIPT_PATH_ESCAPE",
            f"Receipt path {target_path} is outside cache root {cache_root}.",
            "Pass a path located strictly beneath cache root.", exc) from exc
    if create_parent_dirs and rel.parts:
        cache_root.mkdir(parents=True, exist_ok=True)
    dir_count = max(0, len(rel.parts) - 1) if create_parent_dirs else 0
    _walk_contained_path(
        cache_root,
        rel.parts,
        create_dir_count=dir_count,
        label=label,
    )
    return rel.parts


def _lstat_or_none(target_path: Path) -> os.stat_result | None:
    try:
        return os.lstat(target_path)
    except OSError:
        return None


def _classify_open_error(exc: OSError, target_path: Path,
                         label: str) -> FormalGateError:
    if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
        return _gate_err(
            "RECEIPT_SYMLINK_REJECTED",
            f"Refusing symlink while reading {label}: {target_path}",
            "Replace the symlink with a regular JSON file.", exc)
    if exc.errno == errno.ENXIO:
        return _gate_err(
            "RECEIPT_NON_REGULAR_FILE",
            f"Refusing non-regular file for {label}: {target_path}",
            "Remove special file and regenerate receipt.", exc)
    if exc.errno in (errno.EISDIR, errno.EACCES):
        st_l = _lstat_or_none(target_path)
        if st_l is not None and stat.S_ISLNK(st_l.st_mode):
            return _gate_err(
                "RECEIPT_SYMLINK_REJECTED",
                f"Refusing symlink while reading {label}: {target_path}",
                "Replace the symlink with a regular file.", exc)
        if st_l is not None and not stat.S_ISREG(st_l.st_mode):
            return _gate_err(
                "RECEIPT_NON_REGULAR_FILE",
                f"Refusing non-regular file for {label}: {target_path}",
                "Remove non-regular entry in cache.", exc)
    return _gate_err("RECEIPT_READ_ERROR",
                     f"Failed opening {label} at {target_path}: {exc}",
                     "Check file permissions and filesystem state.", exc)


def read_bounded_utf8_no_symlink(
    cache_root: Path,
    target_path: Path,
    *,
    max_bytes: int = DEFAULT_RECEIPT_MAX_BYTES,
    label: str = "receipt",
    strict_utf8: bool = True,
) -> str | None:
    """Reads UTF-8 text using `O_NOFOLLOW`, rejecting symlinks/special files."""
    if isinstance(max_bytes,
                  bool) or not isinstance(max_bytes, int) or (max_bytes < 1):
        raise ValueError(f"Invalid max_bytes={max_bytes!r}: expected int >= 1.")
    _validate_target_path(cache_root, target_path, label=label)
    flags = os.O_RDONLY | _NOFOLLOW_FLAG | _CLOEXEC_FLAG | _NONBLOCK_FLAG | (
        _BINARY_FLAG)
    try:
        fd = os.open(str(target_path), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _classify_open_error(exc, target_path, label) from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _gate_err(
                "RECEIPT_NON_REGULAR_FILE",
                f"Refusing non-regular file for {label}: {target_path}",
                "Remove non-regular entry in receipt cache.")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > max_bytes:
        raise _gate_err(
            "RECEIPT_TOO_LARGE",
            f"{label} at {target_path} exceeds maximum size of "
            f"{max_bytes} bytes.",
            "Check for corrupted cache file or raise max_bytes.")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        if not strict_utf8:
            return None
        raise _gate_err("INVALID_RECEIPT_JSON",
                        f"{label} at {target_path} is not valid UTF-8: {exc}",
                        "Delete corrupted cache file and re-verify.",
                        exc) from exc


def atomic_write_utf8_no_symlink(
    cache_root: Path,
    dest_path: Path,
    content: str,
    *,
    file_mode: int = DEFAULT_FILE_MODE,
    fsync: bool = False,
    label: str = "receipt",
) -> Path:
    """Atomically writes UTF-8 `content` inside `cache_root` safely."""
    _validate_target_path(
        cache_root, dest_path, label=label, create_parent_dirs=True)
    try:
        dest_st = os.lstat(dest_path)
    except FileNotFoundError:
        dest_st = None
    if dest_st is not None and stat.S_ISLNK(dest_st.st_mode):
        raise _gate_err(
            "RECEIPT_SYMLINK_REJECTED",
            f"Refusing to overwrite symlink for {label}: {dest_path}",
            "Remove symlink before writing receipt cache.")
    if dest_st is not None and not stat.S_ISREG(dest_st.st_mode):
        raise _gate_err(
            "RECEIPT_NON_REGULAR_FILE",
            f"Refusing to overwrite non-regular file for {label}: {dest_path}",
            "Remove obstructing non-regular entry in cache.")
    tmp_name = (f".{dest_path.name}.{os.getpid()}."
                f"{threading.get_ident()}.{next(_TMP_SEQ)}.tmp")
    tmp_path = dest_path.parent / tmp_name
    payload = content.encode("utf-8")
    open_flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW_FLAG |
                  _CLOEXEC_FLAG | _BINARY_FLAG)
    fd = os.open(str(tmp_path), open_flags, file_mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        if dest_path.is_symlink():
            raise _gate_err(
                "RECEIPT_SYMLINK_REJECTED",
                f"Refusing to replace symlink for {label}: {dest_path}",
                "Remove symlink before writing receipt cache.")
        os.replace(tmp_path, dest_path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise
    return dest_path


def resolve_authoring_receipt_path(
    formal_cache_root: Path,
    provenance: AuthoringFileProvenance,
) -> Path:
    """Returns `<formal_cache_root>/receipts/<provenance_sha256>_<engine>.json`."""
    filename = compute_receipt_cache_filename(provenance)
    return _check_relative_segments(
        formal_cache_root,
        (AUTHORING_RECEIPT_SUBDIR, filename),
        label="authoring receipt",
    )


def resolve_commit_receipt_path(
    swarm_cache_root: Path,
    target_id: str,
    *,
    revision_id: str = "",
) -> Path:
    """Returns `<swarm_cache_root>/<safe_target>/formal_proof_receipt.json`."""
    safe_target = sanitize_target_id(target_id)
    folder = (f"{safe_target}_{sanitize_target_id(revision_id)}"
              if revision_id.strip() else safe_target)
    return _check_relative_segments(
        swarm_cache_root,
        (folder, FORMAL_PROOF_RECEIPT_FILENAME),
        label="commit receipt",
    )


def resolve_history_path(swarm_cache_root: Path, change_key: str) -> Path:
    """Returns `<swarm_cache_root>/history/<change_key>.formal_receipt.json`."""
    slug = validate_change_key_slug(change_key)
    return _check_relative_segments(
        swarm_cache_root,
        (HISTORY_SUBDIR, f"{slug}.formal_receipt.json"),
        label="history file",
    )


def save_authoring_receipt(
    formal_cache_root: Path,
    receipt: AuthoringFileReceipt,
    *,
    fsync: bool = False,
) -> Path:
    """Atomically writes `AuthoringFileReceipt` keyed by canonical provenance."""
    dest = resolve_authoring_receipt_path(formal_cache_root, receipt.provenance)
    return atomic_write_utf8_no_symlink(
        formal_cache_root,
        dest,
        encode_authoring_receipt_json(receipt),
        fsync=fsync,
        label="authoring receipt",
    )


def load_authoring_receipt(
    formal_cache_root: Path,
    provenance: AuthoringFileProvenance,
    *,
    max_bytes: int = DEFAULT_RECEIPT_MAX_BYTES,
    strict: bool = True,
) -> AuthoringFileReceipt | None:
    """Loads and validates `AuthoringFileReceipt` for `provenance`."""
    path = resolve_authoring_receipt_path(formal_cache_root, provenance)
    raw = read_bounded_utf8_no_symlink(
        formal_cache_root, path, max_bytes=max_bytes,
        label="authoring receipt", strict_utf8=strict)
    if raw is None:
        return None
    try:
        parsed = decode_authoring_receipt_json(raw)
    except ValueError as exc:
        if strict:
            raise _gate_err("INVALID_RECEIPT_JSON",
                            f"Malformed authoring receipt at {path}: {exc}",
                            "Regenerate authoring proof receipt.", exc) from exc
        return None
    if parsed.provenance != provenance:
        if strict:
            raise _gate_err(
                "PROVENANCE_KEY_MISMATCH",
                f"Authoring receipt provenance mismatch at {path}.",
                "Remove stale receipt and re-run formal proof.")
        return None
    return parsed


def save_commit_receipt(
    swarm_cache_root: Path,
    receipt: FormalProofReceipt,
    *,
    target_id: str | None = None,
    revision_id: str = "",
    fsync: bool = False,
) -> Path:
    """Atomically writes commit-scoped `formal_proof_receipt.json`."""
    key_id = receipt.commit_sha if target_id is None else target_id
    dest = resolve_commit_receipt_path(
        swarm_cache_root, key_id, revision_id=revision_id)
    return atomic_write_utf8_no_symlink(
        swarm_cache_root, dest, encode_receipt_json(receipt), fsync=fsync,
        label="formal proof receipt")


def load_commit_receipt(
    swarm_cache_root: Path,
    target_id: str,
    *,
    revision_id: str = "",
    max_bytes: int = DEFAULT_RECEIPT_MAX_BYTES,
    strict: bool = True,
) -> FormalProofReceipt | None:
    """Loads and strictly parses `formal_proof_receipt.json`."""
    path = resolve_commit_receipt_path(
        swarm_cache_root,
        target_id,
        revision_id=revision_id,
    )
    raw = read_bounded_utf8_no_symlink(
        swarm_cache_root, path, max_bytes=max_bytes,
        label="formal proof receipt", strict_utf8=strict)
    if raw is None:
        return None
    try:
        return decode_receipt_json(raw)
    except ValueError as exc:
        if strict:
            raise _gate_err(
                "INVALID_RECEIPT_JSON",
                f"Malformed formal proof receipt at {path}: {exc}",
                "Delete corrupted receipt and re-run review swarm.",
                exc) from exc
        return None


__all__ = [
    "DEFAULT_FILE_MODE",
    "atomic_write_utf8_no_symlink",
    "ensure_contained_dir",
    "load_authoring_receipt",
    "load_commit_receipt",
    "read_bounded_utf8_no_symlink",
    "resolve_authoring_receipt_path",
    "resolve_commit_receipt_path",
    "resolve_history_path",
    "save_authoring_receipt",
    "save_commit_receipt",
]
