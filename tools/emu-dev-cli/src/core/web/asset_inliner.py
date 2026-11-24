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
"""Confined, memoized sibling image asset inliner for zero-JS previews."""

from __future__ import annotations

import base64
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import re
from types import MappingProxyType
from typing import Literal
import urllib.parse

from core.web.security import resolve_within_roots

DEFAULT_MAX_ASSET_BYTES: int = 512 * 1024
MAX_INLINED_ASSET_TOTAL_BYTES: int = 4 * 1024 * 1024

SUPPORTED_IMAGE_MIME_TYPES: Mapping[str, str] = MappingProxyType({
    ".png": "image/png",
    ".svg": "image/svg+xml",
})

AssetInlineReason = Literal[
    "ok",
    "cached",
    "invalid_ref",
    "unsupported_scheme",
    "unsupported_extension",
    "outside_roots",
    "not_found",
    "empty_asset",
    "asset_too_large",
    "budget_exceeded",
    "read_error",
]

_SCHEME_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_DRIVE_PREFIX_RE = re.compile(r"^[a-zA-Z]:")


@dataclass(frozen=True)
class InlinedAssetResult:
    """Result of attempting to inline a single relative `.svg`/`.png` asset."""

    ref: str
    data_uri: str | None
    canonical_path: Path | None = None
    mime_type: str | None = None
    raw_bytes: int = 0
    deduplicated: bool = False
    reason: AssetInlineReason = "ok"

    @property
    def ok(self) -> bool:
        """Returns True when `data_uri` was produced or served from cache."""
        return self.data_uri is not None


def _normalize_relative_asset_ref(
    raw_ref: str,) -> tuple[str | None, AssetInlineReason]:
    """Extracts a relative path from `raw_ref`, rejecting schemes/abs paths."""
    cleaned = raw_ref.strip()
    if not cleaned or "\x00" in cleaned:
        return None, "invalid_ref"
    if cleaned.startswith("//") or cleaned.startswith("\\\\"):
        return None, "unsupported_scheme"
    if _DRIVE_PREFIX_RE.match(cleaned) or _SCHEME_PREFIX_RE.match(cleaned):
        return None, "unsupported_scheme"
    if cleaned.startswith(("/", "\\", "~")):
        return None, "outside_roots"

    # Drop optional query/fragment suffixes (e.g. `./diagram.svg#layer`).
    path_only = cleaned.split("#", 1)[0].split("?", 1)[0].strip()
    if not path_only:
        return None, "invalid_ref"
    decoded = urllib.parse.unquote(path_only)
    if "\x00" in decoded:
        return None, "invalid_ref"
    if decoded.startswith(("/", "\\", "~")):
        return None, "outside_roots"
    if _DRIVE_PREFIX_RE.match(decoded) or _SCHEME_PREFIX_RE.match(decoded):
        return None, "unsupported_scheme"
    return decoded.replace("\\", "/"), "ok"


class MemoizedAssetInliner:
    """Inlines confined `./*.{svg,png}` assets into `data:` base64 URIs.

    Deduplicates repeated canonical filesystem paths inside a single preview
    response and enforces both a per-asset byte limit (default 512 KiB) and a
    cumulative raw-byte ceiling (`MAX_INLINED_ASSET_TOTAL_BYTES` = 4 MiB).
    """

    def __init__(
        self,
        allowed_roots: Iterable[str | Path],
        *,
        max_asset_bytes: int = DEFAULT_MAX_ASSET_BYTES,
        max_total_bytes: int = MAX_INLINED_ASSET_TOTAL_BYTES,
    ) -> None:
        roots_tuple = tuple(Path(r) for r in allowed_roots)
        if not roots_tuple:
            raise ValueError(
                "MemoizedAssetInliner requires at least one allowed root path.")
        if max_asset_bytes < 0:
            raise ValueError(
                f"max_asset_bytes must be >= 0, got {max_asset_bytes}.")
        if max_total_bytes < 0:
            raise ValueError(
                f"max_total_bytes must be >= 0, got {max_total_bytes}.")
        self._allowed_roots: tuple[Path, ...] = roots_tuple
        self._max_asset_bytes: int = int(max_asset_bytes)
        self._max_total_bytes: int = int(max_total_bytes)
        self._cache: dict[str, tuple[str, str, int, Path]] = {}
        self._total_bytes: int = 0

    @property
    def allowed_roots(self) -> tuple[Path, ...]:
        """Returns configured confinement root paths."""
        return self._allowed_roots

    @property
    def max_asset_bytes(self) -> int:
        """Returns maximum raw bytes permitted per individual asset."""
        return self._max_asset_bytes

    @property
    def max_total_bytes(self) -> int:
        """Returns cumulative raw-byte ceiling for unique inlined assets."""
        return self._max_total_bytes

    @property
    def total_bytes_inlined(self) -> int:
        """Returns total unique raw bytes charged against the budget so far."""
        return self._total_bytes

    @property
    def remaining_budget_bytes(self) -> int:
        """Returns remaining raw bytes available before the total cap hits."""
        return max(0, self._max_total_bytes - self._total_bytes)

    @property
    def cached_count(self) -> int:
        """Returns the number of unique canonical assets memoized in memory."""
        return len(self._cache)

    def reset(self) -> None:
        """Clears the in-memory memo cache and resets total inlined bytes."""
        self._cache.clear()
        self._total_bytes = 0

    def _resolve_confined_asset(
        self,
        ref: str,
        base_dir: str | Path,
    ) -> tuple[Path | None, str | None, AssetInlineReason]:
        """Validates `ref` and dereferences it inside `allowed_roots`."""
        rel_path, err_reason = _normalize_relative_asset_ref(ref)
        if rel_path is None:
            return None, None, err_reason
        if Path(rel_path).suffix.lower() not in SUPPORTED_IMAGE_MIME_TYPES:
            return None, None, "unsupported_extension"
        resolved_base = resolve_within_roots(base_dir, self._allowed_roots)
        if resolved_base is None:
            return None, None, "outside_roots"
        resolved = resolve_within_roots(
            Path(resolved_base) / rel_path, self._allowed_roots)
        if resolved is None:
            return None, None, "outside_roots"
        # Re-check the suffix after dereferencing symlinks so a symlink named
        # `foo.svg` pointing at `secret.txt` cannot masquerade as an image.
        target_mime = SUPPORTED_IMAGE_MIME_TYPES.get(resolved.suffix.lower())
        if target_mime is None:
            return resolved, None, "unsupported_extension"
        return resolved, target_mime, "ok"

    def _read_bounded_asset(
        self,
        ref: str,
        resolved: Path,
        mime_type: str,
    ) -> InlinedAssetResult:
        """Reads up to `max_asset_bytes + 1` bytes and caches on success."""
        if not resolved.is_file():
            return InlinedAssetResult(
                ref=ref,
                data_uri=None,
                canonical_path=resolved,
                mime_type=mime_type,
                reason="not_found",
            )
        try:
            with resolved.open("rb") as fh:
                st_size = os.fstat(fh.fileno()).st_size
                raw = fh.read(self._max_asset_bytes + 1)
        except OSError:
            return InlinedAssetResult(
                ref=ref,
                data_uri=None,
                canonical_path=resolved,
                mime_type=mime_type,
                reason="read_error",
            )
        raw_len = len(raw)
        if raw_len == 0:
            return InlinedAssetResult(
                ref=ref,
                data_uri=None,
                canonical_path=resolved,
                mime_type=mime_type,
                raw_bytes=0,
                reason="empty_asset",
            )
        if raw_len > self._max_asset_bytes:
            return InlinedAssetResult(
                ref=ref,
                data_uri=None,
                canonical_path=resolved,
                mime_type=mime_type,
                raw_bytes=max(raw_len, st_size),
                reason="asset_too_large",
            )
        if self._total_bytes + raw_len > self._max_total_bytes:
            return InlinedAssetResult(
                ref=ref,
                data_uri=None,
                canonical_path=resolved,
                mime_type=mime_type,
                raw_bytes=raw_len,
                reason="budget_exceeded",
            )
        encoded = base64.b64encode(raw).decode("ascii")
        data_uri = f"data:{mime_type};base64,{encoded}"
        self._cache[str(resolved)] = (data_uri, mime_type, raw_len, resolved)
        self._total_bytes += raw_len
        return InlinedAssetResult(
            ref=ref,
            data_uri=data_uri,
            canonical_path=resolved,
            mime_type=mime_type,
            raw_bytes=raw_len,
            deduplicated=False,
            reason="ok",
        )

    def inline_asset(
        self,
        ref: str,
        base_dir: str | Path,
    ) -> InlinedAssetResult:
        """Resolves, bounds-checks, base64-encodes, and caches a sibling asset.

        Symlink containment is enforced by `resolve_within_roots`. Duplicate
        canonical targets reuse the memoized `data:` URI without re-reading the
        file or double-charging `total_bytes_inlined`.
        """
        resolved, target_mime, reason = self._resolve_confined_asset(
            ref, base_dir)
        if target_mime is None or resolved is None:
            return InlinedAssetResult(
                ref=ref,
                data_uri=None,
                canonical_path=resolved,
                reason=reason,
            )
        cached = self._cache.get(str(resolved))
        if cached is not None:
            uri, cached_mime, raw_len, cached_path = cached
            return InlinedAssetResult(
                ref=ref,
                data_uri=uri,
                canonical_path=cached_path,
                mime_type=cached_mime,
                raw_bytes=raw_len,
                deduplicated=True,
                reason="cached",
            )
        return self._read_bounded_asset(ref, resolved, target_mime)

    def inline_uri(self, ref: str, base_dir: str | Path) -> str | None:
        """Convenience wrapper returning the inlined `data:` URI or None."""
        return self.inline_asset(ref, base_dir).data_uri

    def cached_uris(self) -> dict[str, str]:
        """Returns a copy mapping canonical path string to memoized data URI."""
        return {key: entry[0] for key, entry in self._cache.items()}


__all__ = [
    "AssetInlineReason",
    "DEFAULT_MAX_ASSET_BYTES",
    "InlinedAssetResult",
    "MAX_INLINED_ASSET_TOTAL_BYTES",
    "MemoizedAssetInliner",
    "SUPPORTED_IMAGE_MIME_TYPES",
]
