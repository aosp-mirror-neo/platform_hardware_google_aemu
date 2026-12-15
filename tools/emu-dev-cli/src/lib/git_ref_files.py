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
"""`packed-refs` parsing and loose `refs/` directory scanning helpers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

from lib.git_primitives import GitRefSnapshotError, is_commit_oid

MAX_LOOSE_REF_BYTES: Final[int] = 4096
MAX_PACKED_REFS_BYTES: Final[int] = 16 * 1024 * 1024


def parse_packed_refs_with_peeled(
    text: str,) -> tuple[dict[str, str], dict[str, str]]:
    """Parses `packed-refs` text into `(refs, peeled_tags)` mappings."""
    refs: dict[str, str] = {}
    peeled: dict[str, str] = {}
    last_ref: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line or line.startswith("#"):
            last_ref = None
            continue
        if line.startswith("^"):
            cand = line[1:].strip()
            if last_ref is not None and is_commit_oid(cand):
                peeled[last_ref] = cand.lower()
            last_ref = None
            continue
        parts = line.split(" ", 1)
        if len(parts) != 2:
            last_ref = None
            continue
        oid, ref_name = parts[0].strip(), parts[1].strip()
        if ref_name and is_commit_oid(oid):
            refs[ref_name] = oid.lower()
            last_ref = ref_name
        else:
            last_ref = None
    return refs, peeled


def parse_packed_refs_text(text: str) -> dict[str, str]:
    """Parses `packed-refs` text skipping `#` comments and `^` peeled tags."""
    refs, _ = parse_packed_refs_with_peeled(text)
    return refs


def read_packed_refs_file(
    packed_path: Path,
    *,
    max_bytes: int = MAX_PACKED_REFS_BYTES,
) -> tuple[dict[str, str], dict[str, str]]:
    """Safely reads & parses `commondir/packed-refs` with a byte cap."""
    if not packed_path.is_file():
        return {}, {}
    try:
        with packed_path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise GitRefSnapshotError(
            f"Unable to read packed-refs {packed_path}: {exc}",
            error_code="PACKED_REFS_READ_ERROR",
            cause=exc) from exc
    if len(raw) > max_bytes:
        raise GitRefSnapshotError(
            f"packed-refs exceeds maximum size ({max_bytes} bytes).",
            error_code="PACKED_REFS_TOO_LARGE")
    text = raw.decode("utf-8", errors="replace")
    return parse_packed_refs_with_peeled(text)


def scan_loose_refs(
    refs_dir: Path,
    *,
    direct_refs: dict[str, str],
    symbolic_refs: dict[str, str],
    loose_names: set[str],
    peeled_tags: dict[str, str] | None = None,
    max_ref_bytes: int = MAX_LOOSE_REF_BYTES,
) -> None:
    """Overlays loose ref files onto `direct_refs` / `symbolic_refs`."""
    if not refs_dir.is_dir():
        return
    refs_root_res = refs_dir.resolve(strict=False)
    for root_str, dirs, files in os.walk(refs_dir):
        dirs.sort()
        files.sort()
        root_path = Path(root_str)
        for fname in files:
            if fname.endswith(".lock"):
                continue
            fpath = root_path / fname
            if fpath.is_symlink():
                if not fpath.resolve(
                        strict=False).is_relative_to(refs_root_res):
                    continue
            try:
                with fpath.open("rb") as handle:
                    raw = handle.read(max_ref_bytes + 1)
                if len(raw) > max_ref_bytes:
                    continue
                text = raw.decode("utf-8", errors="strict").strip()
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            ref_name = f"refs/{fpath.relative_to(refs_dir).as_posix()}"
            if text.startswith("ref:"):
                target = text[4:].strip()
                if target:
                    symbolic_refs[ref_name] = target
                    direct_refs.pop(ref_name, None)
                    if peeled_tags is not None:
                        peeled_tags.pop(ref_name, None)
                    loose_names.add(ref_name)
            elif is_commit_oid(text):
                direct_refs[ref_name] = text.lower()
                symbolic_refs.pop(ref_name, None)
                if peeled_tags is not None:
                    peeled_tags.pop(ref_name, None)
                loose_names.add(ref_name)


__all__ = [
    "MAX_LOOSE_REF_BYTES",
    "MAX_PACKED_REFS_BYTES",
    "parse_packed_refs_text",
    "parse_packed_refs_with_peeled",
    "read_packed_refs_file",
    "scan_loose_refs",
]
