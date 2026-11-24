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
"""Pure zero-I/O commit-diff scanner for formal spec paths and manifests."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Final, NamedTuple, Protocol

from lib.commit_file_provider import (
    BlobTooLargeError,
    CommitFileProviderError,
    EncodingErrorMode,
    PathContainmentError,
    TreeDiffEntry,
)
from lib.formal.anchors import normalize_relative_path
from lib.formal.manifest_monotonic import (
    FORMAL_SPEC_EXTENSIONS,
    FORMAL_SPEC_FILENAMES,
    VERIFICATION_MANIFEST_PATH,
    normalize_manifest_path,
)

__PURE_ZERO_IO__: Final[bool] = True

ALLOWED_REGULAR_MODES: Final[frozenset[str]] = frozenset(
    {"", "100644", "100755"})
_CFG_EXTENSION: Final[str] = ".cfg"
_NON_CFG_FORMAL_EXTENSIONS: Final[frozenset[str]] = (
    frozenset(FORMAL_SPEC_EXTENSIONS) - frozenset({_CFG_EXTENSION}))
_MANIFEST_DIR_PREFIX: Final[str] = (
    PurePosixPath(VERIFICATION_MANIFEST_PATH).parent.as_posix().rstrip("/") +
    "/")
_FORMAL_HEADER_TOKENS: Final[tuple[str, ...]] = tuple(
    tok.lower() for tok in (
        *sorted(_NON_CFG_FORMAL_EXTENSIONS),
        *sorted(FORMAL_SPEC_FILENAMES),
        PurePosixPath(VERIFICATION_MANIFEST_PATH).name,
    ))
_MANIFEST_DIR_TOKEN: Final[str] = _MANIFEST_DIR_PREFIX.lower()
_CFG_EXTENSION_TOKEN: Final[str] = _CFG_EXTENSION.lower()


class BlobTextReader(Protocol):
    """Minimal blob-read contract shared by formal scanners and hygiene checks."""

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        ...


class ScannedFormalEntry(NamedTuple):
    """Normalized formal-spec diff entry extracted from `TreeDiffEntry`."""

    entry: TreeDiffEntry
    raw_path: str
    is_removed: bool


class ManifestModeIssue(NamedTuple):
    """Non-regular file mode detected on a verification manifest diff entry."""

    raw_path: str
    new_mode: str


class ScannedFormalDiffs(NamedTuple):
    """Classified formal-spec entries, `.cfg` candidates, and manifests."""

    formal_entries: tuple[ScannedFormalEntry, ...]
    cfg_candidates: tuple[ScannedFormalEntry, ...]
    manifest_cands: tuple[str, ...]
    manifest_mode_issues: tuple[ManifestModeIssue, ...]


class _NormalizedDiffSide(NamedTuple):
    raw_path: str
    norm_path: str
    tla_stem: str | None
    is_direct_formal: bool
    is_cfg: bool


class _NormalizedDiffEntry(NamedTuple):
    entry: TreeDiffEntry
    new_side: _NormalizedDiffSide | None
    old_side: _NormalizedDiffSide | None


def stanza_mentions_formal_path(stanza_lines: Sequence[str]) -> bool:
    """Returns True when a stanza header references a formal spec, manifest, or manifest-dir `.cfg`.

    Plain `.cfg` files outside `docs/verification/` (such as `setup.cfg` or
    `PREUPLOAD.cfg`) are excluded here to align with `scan_formal_diffs`, except
    when the same stanza header also references `.tla` or manifest paths.
    """
    for line in stanza_lines:
        if line.startswith("@@"):
            break
        low = line.lower()
        if any(tok in low for tok in _FORMAL_HEADER_TOKENS):
            return True
        if _CFG_EXTENSION_TOKEN in low and _MANIFEST_DIR_TOKEN in low:
            return True
    return False


def _has_sibling_tla(
    provider: BlobTextReader,
    sha: str,
    raw_path: str,
    diff_tla_stems: frozenset[str],
) -> bool:
    """Returns True when a same-stem `.tla` file sits next to `raw_path`."""
    stem = PurePosixPath(raw_path).with_suffix("").as_posix()
    if stem in diff_tla_stems:
        return True
    for ext in (".tla", ".TLA"):
        try:
            if provider.read_blob_text(
                    sha, f"{stem}{ext}", encoding_errors="replace") is not None:
                return True
        except (BlobTooLargeError, PathContainmentError):
            # Fail closed on oversized/uncontained .tla so .cfg is screened.
            return True
        except CommitFileProviderError as exc:
            if exc.error_code == "COMMIT_NOT_FOUND":
                # Missing/unresolvable commit ref has no sibling .tla; propagate
                # real git/decode errors instead of masking them as absent.
                return False
            raise
    return False


def _is_formal_spec_path(
    side: _NormalizedDiffSide,
    *,
    provider: BlobTextReader,
    sha: str,
    diff_tla_stems: frozenset[str],
) -> bool:
    """Classifies formal spec paths; `.cfg` requires manifest dir or sibling `.tla`."""
    if side.is_direct_formal:
        return True
    if not side.is_cfg:
        return False
    if side.norm_path.startswith(_MANIFEST_DIR_PREFIX):
        return True
    return _has_sibling_tla(provider, sha, side.raw_path, diff_tla_stems)


def _normalize_diff_side(
    raw_side: str | None,
    *,
    label: str,
) -> _NormalizedDiffSide | None:
    if not raw_side or raw_side == "/dev/null":
        return None
    raw_norm = normalize_relative_path(raw_side, label=label)
    posix = PurePosixPath(raw_norm)
    suffix = posix.suffix.lower()
    tla_stem = posix.with_suffix("").as_posix() if suffix == ".tla" else None
    is_direct_formal = (
        posix.name.lower() in FORMAL_SPEC_FILENAMES
        or suffix in _NON_CFG_FORMAL_EXTENSIONS
    )
    return _NormalizedDiffSide(
        raw_path=raw_norm,
        norm_path=normalize_manifest_path(raw_norm),
        tla_stem=tla_stem,
        is_direct_formal=is_direct_formal,
        is_cfg=(suffix == _CFG_EXTENSION),
    )


def scan_formal_diffs(
    diffs: Sequence[TreeDiffEntry],
    provider: BlobTextReader,
    base: str,
    tip: str,
) -> ScannedFormalDiffs:
    """Extracts `ScannedFormalEntry` items, `.cfg` candidates, and manifests."""
    norm_entries: list[_NormalizedDiffEntry] = []
    tip_stems: set[str] = set()
    base_stems: set[str] = set()
    for entry in diffs:
        new_side = _normalize_diff_side(entry.new_path, label="new_path")
        old_side = _normalize_diff_side(entry.old_path, label="old_path")
        if new_side is not None and new_side.tla_stem is not None:
            tip_stems.add(new_side.tla_stem)
        if old_side is not None and old_side.tla_stem is not None:
            base_stems.add(old_side.tla_stem)
        norm_entries.append(_NormalizedDiffEntry(entry, new_side, old_side))
    tip_tla_stems = frozenset(tip_stems)
    base_tla_stems = frozenset(base_stems)
    formal_entries: list[ScannedFormalEntry] = []
    cfg_candidates: list[ScannedFormalEntry] = []
    manifest_cands: list[str] = []
    manifest_mode_issues: list[ManifestModeIssue] = []
    for norm_entry in norm_entries:
        entry = norm_entry.entry
        new_side = norm_entry.new_side
        old_side = norm_entry.old_side
        for side in (new_side, old_side):
            if (side is not None
                    and side.norm_path == VERIFICATION_MANIFEST_PATH
                    and side.raw_path not in manifest_cands):
                manifest_cands.append(side.raw_path)
        if (new_side is not None
                and new_side.norm_path == VERIFICATION_MANIFEST_PATH
                and entry.new_mode not in ALLOWED_REGULAR_MODES):
            manifest_mode_issues.append(
                ManifestModeIssue(new_side.raw_path, entry.new_mode))
        sides_to_classify: list[tuple[_NormalizedDiffSide, str,
                                      frozenset[str], bool]] = []
        if new_side is not None:
            sides_to_classify.append((new_side, tip, tip_tla_stems, False))
        if (old_side is not None
                and (new_side is None or old_side.raw_path != new_side.raw_path)
                and entry.status != "C"):
            sides_to_classify.append((old_side, base, base_tla_stems, True))
        for side, sha, stems, is_removed in sides_to_classify:
            if _is_formal_spec_path(
                    side,
                    provider=provider,
                    sha=sha,
                    diff_tla_stems=stems,
            ):
                formal_entries.append(
                    ScannedFormalEntry(entry, side.raw_path, is_removed))
            elif side.is_cfg:
                cfg_candidates.append(
                    ScannedFormalEntry(entry, side.raw_path, is_removed))
    return ScannedFormalDiffs(
        formal_entries=tuple(formal_entries),
        cfg_candidates=tuple(cfg_candidates),
        manifest_cands=tuple(manifest_cands),
        manifest_mode_issues=tuple(manifest_mode_issues),
    )


__all__ = [
    "ALLOWED_REGULAR_MODES",
    "BlobTextReader",
    "ManifestModeIssue",
    "ScannedFormalDiffs",
    "ScannedFormalEntry",
    "scan_formal_diffs",
    "stanza_mentions_formal_path",
]
