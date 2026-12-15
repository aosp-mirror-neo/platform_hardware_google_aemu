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
"""SHA-256 verification, JAR classfile scanning, and safe ZIP extraction."""

from __future__ import annotations

import hashlib
import lzma
import os
from pathlib import Path, PurePosixPath
import struct
from typing import Final
import unicodedata
import zipfile
import zlib

from lib.formal.toolchain_lock import ensure_not_symlink
from lib.formal.toolchain_models import ZipSafetyLimits
from lib.formal.toolchain_parsing import (classify_zip_entry_mode,
                                          parse_classfile_version,
                                          parse_multi_release_entry_version,
                                          validate_zip_entry_name)
from lib.formal.toolchain_types import (DEFAULT_DOWNLOAD_CHUNK_BYTES,
                                        DEFAULT_MAX_ARCHIVE_ENTRIES,
                                        JAVA_CLASSFILE_BASE, TLC_CLASS_ENTRY,
                                        ToolchainError, ToolchainIntegrityError,
                                        validate_positive_int,
                                        validate_sha256_hex)

_CHUNK_BYTES: Final[int] = DEFAULT_DOWNLOAD_CHUNK_BYTES
_CORRUPT_ARCHIVE_ERRORS: Final[tuple[type[BaseException], ...]] = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    RuntimeError,
    OSError,
    zlib.error,
    lzma.LZMAError,
    EOFError,
    struct.error,
    UnicodeDecodeError,
)


def compute_file_sha256(
    path: Path,
    *,
    max_bytes: int | None = None,
    chunk_bytes: int = _CHUNK_BYTES,
) -> str:
    """Computes the lowercase SHA-256 hex digest of `path`."""
    chunk_sz = validate_positive_int(chunk_bytes, "chunk_bytes")
    limit = (validate_positive_int(max_bytes, "max_bytes")
             if max_bytes is not None else None)
    digest = hashlib.sha256()
    seen = 0
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(chunk_sz)
                if not chunk:
                    break
                seen += len(chunk)
                if limit is not None and seen > limit:
                    raise ToolchainIntegrityError(
                        f"File '{path}' exceeds limit ({limit} bytes).",
                        remediation="Remove oversized artifact and re-fetch.")
                digest.update(chunk)
    except OSError as exc:
        raise ToolchainError(
            f"Unable to read '{path}' for SHA-256 verification: {exc}",
            remediation=f"Verify '{path}' exists and is readable.",
            cause=exc) from exc
    return digest.hexdigest()


def verify_file_sha256(
    path: Path,
    expected_sha256: str,
    *,
    label: str = "artifact",
    max_bytes: int | None = None,
) -> str:
    """Verifies that `path` matches `expected_sha256`, failing closed."""
    expected = validate_sha256_hex(expected_sha256, label=f"{label}.sha256")
    actual = compute_file_sha256(path, max_bytes=max_bytes)
    if actual != expected:
        raise ToolchainIntegrityError(
            f"SHA-256 mismatch for {label} '{path}': "
            f"expected {expected}, got {actual}.",
            remediation="Delete the cached file or re-run with force_refresh.",
            details={
                "path": str(path),
                "expected_sha256": expected,
                "actual_sha256": actual
            })
    return actual


def _read_jar_class_header(zf: zipfile.ZipFile,
                           info: zipfile.ZipInfo) -> tuple[int, int]:
    is_sym, is_spec, _ = classify_zip_entry_mode(info.external_attr)
    if is_sym or is_spec:
        raise ToolchainIntegrityError(
            f"JAR entry '{info.filename}' has unsafe file mode.")
    with zf.open(info, "r") as stream:
        return parse_classfile_version(stream.read(8), entry_name=info.filename)


def _scan_jar_class_entries(
    zf: zipfile.ZipFile,
    infos: list[zipfile.ZipInfo],
    seen_req: set[int],
    base_max: int,
) -> int:
    """Scans JAR `.class` headers, enforcing JEP 238 multi-release ceilings."""
    max_major = base_max
    for info in infos:
        name = info.filename
        if (id(info) in seen_req or info.is_dir() or
                not name.endswith(".class")):
            continue
        major, _ = _read_jar_class_header(zf, info)
        mr_ver = parse_multi_release_entry_version(name)
        if mr_ver is None:
            max_major = max(max_major, major)
            continue
        ceiling = mr_ver + JAVA_CLASSFILE_BASE
        if major > ceiling:
            raise ToolchainIntegrityError(
                f"Multi-release entry '{name}' declares classfile {major}.0 "
                f"exceeding Java {mr_ver} ceiling {ceiling}.0.")
    return max_major


def inspect_jar_classfile_versions(
    jar_path: Path,
    *,
    required_entry: str = TLC_CLASS_ENTRY,
    scan_all_classes: bool = True,
    max_entries: int = DEFAULT_MAX_ARCHIVE_ENTRIES,
) -> tuple[int, int, int]:
    """Reads `required_entry` `(major, minor)` and max base `.class` major.

    Enforces JEP 238 bounds on `META-INF/versions/<N>/*.class` (`N >= 9`):
    every versioned entry must satisfy safe file mode, non-preview bytecode,
    and `major <= N + 44`. Compliant versioned entries do not bump the base
    `max_major` so multi-release JAR checks stay independent of target JDK.
    """
    entry_cap = validate_positive_int(max_entries, "max_entries")
    if not jar_path.is_file():
        raise ToolchainIntegrityError(
            f"JAR file not found: '{jar_path}'.",
            remediation="Provide an existing tla2tools.jar path.")
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > entry_cap:
                raise ToolchainIntegrityError(
                    f"JAR '{jar_path}' exceeds max entry count "
                    f"({len(infos)} > {entry_cap}).",
                    remediation="Refusing abnormally large ZIP/JAR archive.")
            req_infos = [
                i for i in infos
                if i.filename == required_entry and not i.is_dir()
            ]
            if not req_infos:
                raise ToolchainIntegrityError(
                    f"JAR '{jar_path}' missing required '{required_entry}'.",
                    remediation="Provide a valid upstream tla2tools.jar.")
            tlc_major, tlc_minor = _read_jar_class_header(zf, req_infos[0])
            max_major = tlc_major
            for dup in req_infos[1:]:
                dmaj, dmin = _read_jar_class_header(zf, dup)
                if dmaj > max_major:
                    max_major = dmaj
                    tlc_major, tlc_minor = dmaj, dmin
            if scan_all_classes:
                max_major = _scan_jar_class_entries(zf, infos,
                                                    {id(i) for i in req_infos},
                                                    max_major)
            return tlc_major, tlc_minor, max_major
    except ToolchainError:
        raise
    except _CORRUPT_ARCHIVE_ERRORS as exc:
        raise ToolchainIntegrityError(
            f"Invalid or unreadable JAR archive '{jar_path}': {exc}",
            remediation="Replace with a valid uncorrupted tla2tools.jar.",
            cause=exc) from exc


def _resolve_safe_file_mode(rel_path: PurePosixPath, safe_perm: int) -> int:
    if safe_perm == 0:
        is_bin = len(rel_path.parts) >= 2 and rel_path.parts[-2] == "bin"
        return 0o755 if is_bin else 0o644
    if safe_perm & 0o111:
        return (safe_perm & 0o755) | 0o700
    return (safe_perm & 0o644) | 0o600


def _norm_entry_key(rel_key: str) -> str:
    return unicodedata.normalize("NFC", rel_key).casefold()


def _mkdir_no_symlink(parts: tuple[str, ...], staging_root: Path,
                      resolved_root: Path) -> Path:
    """Creates subdirectories segment-by-segment without traversing symlinks."""
    cur = staging_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ToolchainIntegrityError(
                f"Refusing symlink component '{cur}' inside staging dir.")
        if cur.exists():
            if not cur.is_dir():
                raise ToolchainIntegrityError(
                    f"Path component '{cur}' collides with an existing file.")
        else:
            cur.mkdir()
    if not cur.resolve().is_relative_to(resolved_root):
        raise ToolchainIntegrityError(
            f"Directory '{cur}' escapes staging root '{staging_root}'.")
    return cur


def _extract_single_file(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    target: Path,
    rel_posix: PurePosixPath,
    safe_perm: int,
    limits: ZipSafetyLimits,
    total_so_far: int,
    effective_os: str,
) -> int:
    """Streams one ZIP entry using `O_CREAT|O_EXCL|O_NOFOLLOW` and `fchmod`."""
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL |
             getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(os.fspath(target), flags, 0o600)
    try:
        dst = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise
    entry_written = 0
    total = total_so_far
    with zf.open(info, "r") as src, dst:
        while True:
            chunk = src.read(_CHUNK_BYTES)
            if not chunk:
                break
            entry_written += len(chunk)
            total += len(chunk)
            if entry_written > limits.max_entry_bytes:
                raise ToolchainIntegrityError(
                    f"Decompressed ZIP entry '{info.filename}' exceeds "
                    f"{limits.max_entry_bytes} bytes.")
            if total > limits.max_total_bytes:
                raise ToolchainIntegrityError(
                    f"Archive decompressed size exceeds "
                    f"{limits.max_total_bytes} bytes.")
            dst.write(chunk)
        if effective_os != "nt":
            mode = _resolve_safe_file_mode(rel_posix, safe_perm)
            fchmod = getattr(os, "fchmod", None)
            if fchmod is not None:
                fchmod(dst.fileno(), mode)
            else:
                os.chmod(target, mode)
    return total


def _ancestor_keys(rel_posix: PurePosixPath) -> tuple[str, ...]:
    """Returns NFC + casefolded keys for every parent directory prefix."""
    return tuple(
        _norm_entry_key("/".join(rel_posix.parts[:i]))
        for i in range(1, len(rel_posix.parts)))


def _check_entry_collisions(
    rel_posix: PurePosixPath,
    entry_name: str,
    *,
    is_dir: bool,
    seen_files: set[str],
    seen_dirs: set[str],
) -> tuple[str, tuple[str, ...]]:
    """Checks case/Unicode-normalized file-vs-dir and ancestor collisions."""
    norm_key = _norm_entry_key(rel_posix.as_posix())
    ancestors = _ancestor_keys(rel_posix)
    for prefix in ancestors:
        if prefix in seen_files:
            raise ToolchainIntegrityError(
                f"Path component of '{entry_name}' collides with an "
                "extracted file.")
    if is_dir:
        if norm_key in seen_files:
            raise ToolchainIntegrityError(
                f"Directory entry '{entry_name}' collides with an "
                "extracted file.")
        return norm_key, ancestors
    if norm_key in seen_files:
        raise ToolchainIntegrityError(
            f"Duplicate or colliding ZIP entry '{entry_name}'.")
    if norm_key in seen_dirs:
        raise ToolchainIntegrityError(
            f"File entry '{entry_name}' collides with directory.")
    return norm_key, ancestors


def _validate_zip_entry(info: zipfile.ZipInfo) -> tuple[PurePosixPath, int]:
    """Validates encryption, ZipSlip path, and POSIX mode of one entry."""
    if info.flag_bits & 0x1:
        raise ToolchainIntegrityError(
            f"Refusing encrypted ZIP entry '{info.filename}'.")
    rel_posix = validate_zip_entry_name(info.filename)
    is_sym, is_spec, safe_perm = classify_zip_entry_mode(info.external_attr)
    if is_sym:
        raise ToolchainIntegrityError(
            f"Refusing symlink entry '{info.filename}'.",
            remediation="Archives must not contain POSIX symlinks.")
    if is_spec:
        raise ToolchainIntegrityError(
            f"Refusing special file entry '{info.filename}'.")
    return rel_posix, safe_perm


def safe_extract_zip(
    archive_path: Path,
    staging_dir: Path,
    *,
    limits: ZipSafetyLimits | None = None,
    os_name: str | None = None,
) -> tuple[str, ...]:
    """Safely extracts a `.zip` archive into `staging_dir` with full guards."""
    active = ZipSafetyLimits() if limits is None else limits
    effective_os = os.name if os_name is None else os_name
    ensure_not_symlink(archive_path, "archive file")
    ensure_not_symlink(staging_dir, "staging directory")
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        resolved_root = staging_dir.resolve()
    except OSError as exc:
        raise ToolchainError(
            f"Failed to prepare staging directory '{staging_dir}': {exc}",
            error_code="TOOLCHAIN_STORAGE_ERROR",
            remediation=(
                "Check cache directory permissions and free disk space."),
            cause=exc) from exc

    extracted: list[str] = []
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    declared_total = 0
    actual_total = 0
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > active.max_entries:
                raise ToolchainIntegrityError(
                    f"Archive '{archive_path.name}' has {len(infos)} entries "
                    f"(limit {active.max_entries}).")
            for info in infos:
                rel_posix, safe_perm = _validate_zip_entry(info)
                is_dir = info.is_dir()
                norm_key, ancestors = _check_entry_collisions(
                    rel_posix,
                    info.filename,
                    is_dir=is_dir,
                    seen_files=seen_files,
                    seen_dirs=seen_dirs)
                if is_dir:
                    _mkdir_no_symlink(rel_posix.parts, staging_dir,
                                      resolved_root)
                    seen_dirs.update(ancestors)
                    seen_dirs.add(norm_key)
                    continue
                if info.file_size > active.max_entry_bytes:
                    raise ToolchainIntegrityError(
                        f"ZIP entry '{info.filename}' declared size "
                        f"{info.file_size} > {active.max_entry_bytes} bytes.")
                declared_total += info.file_size
                if declared_total > active.max_total_bytes:
                    raise ToolchainIntegrityError(
                        f"Archive '{archive_path.name}' declared total exceeds "
                        f"{active.max_total_bytes} bytes.")
                parent_dir = _mkdir_no_symlink(rel_posix.parts[:-1],
                                               staging_dir, resolved_root)
                target = parent_dir / rel_posix.parts[-1]
                if target.is_symlink():
                    raise ToolchainIntegrityError(
                        f"Refusing symlink target '{target}'.")
                if target.is_dir():
                    raise ToolchainIntegrityError(
                        f"File entry '{info.filename}' collides with directory."
                    )
                if not (parent_dir.resolve() /
                        target.name).is_relative_to(resolved_root):
                    raise ToolchainIntegrityError(
                        f"ZIP entry '{info.filename}' escapes staging root.")
                seen_files.add(norm_key)
                seen_dirs.update(ancestors)
                actual_total = _extract_single_file(zf, info, target, rel_posix,
                                                    safe_perm, active,
                                                    actual_total, effective_os)
                extracted.append(rel_posix.as_posix())
    except ToolchainError:
        raise
    except _CORRUPT_ARCHIVE_ERRORS as exc:
        raise ToolchainIntegrityError(
            f"Failed to extract archive '{archive_path}': {exc}",
            remediation="Re-download a clean archive and verify its SHA-256.",
            cause=exc) from exc
    return tuple(extracted)
