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
"""Pure zero-I/O symbol-token verification and blob-text resolution helpers."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Final

# Import purely from `lib.commit_provider_types` (`__PURE_ZERO_IO__ = True`)
# so importing `lib.formal.anchors` never drags in Git subprocess adapters.
from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
)
from lib.formal.anchor_primitives import (
    AnchorImageRole,
    FormalGateError,
    HunkRing,
    normalize_path_map,
    normalize_relative_path,
    split_blob_lines,
)
from lib.formal.anchor_types import StatefulHunkSpan, SymbolAnchor
from lib.formal.coverage_map_types import AnchorViolation
from lib.formal.diff_span_types import FileDiffLineSpans

__PURE_ZERO_IO__: Final[bool] = True

_IDENT_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"\w")


def contains_symbol_token(text: str, symbol_name: str) -> bool:
    """Returns True when `symbol_name` occurs as a bounded token in `text`.

    Uses Unicode `\\w` boundaries on leading/trailing identifier characters so
    `foo` does not match `foobar`, while supporting Unicode/emoji names such
    as `测试_🚀_é` and qualified names such as `Foo::bar`.
    """
    sym = symbol_name.strip()
    if not text or not sym:
        return False
    lead = r"(?<!\w)" if _IDENT_CHAR_RE.fullmatch(sym[0]) else ""
    tail = r"(?!\w)" if _IDENT_CHAR_RE.fullmatch(sym[-1]) else ""
    return re.search(f"{lead}{re.escape(sym)}{tail}", text) is not None


def verify_anchor_against_text(
    anchor: SymbolAnchor,
    blob_text: str | None,
    *,
    expected_path: str | None = None,
    verify_symbol_token: bool = True,
) -> tuple[AnchorViolation, ...]:
    """Checks path parity, line bounds, and symbol presence inside `blob_text`."""
    role = anchor.image_role
    path = anchor.file_path
    sym = anchor.symbol_name
    out: list[AnchorViolation] = []
    if expected_path is not None:
        norm_exp = normalize_relative_path(expected_path, label="expected_path")
        if path != norm_exp:
            out.append(
                AnchorViolation(
                    code="ANCHOR_PATH_MISMATCH",
                    file_path=path,
                    image_role=role,
                    symbol_name=sym,
                    message=(f"{role}-image anchor targets {path!r}, expected "
                             f"{norm_exp!r}."),
                    remediation=f"Update anchor path to {norm_exp!r}.",
                    details={
                        "actual_path": path,
                        "expected_path": norm_exp
                    },
                ))
    if blob_text is None:
        out.append(
            AnchorViolation(
                code="ANCHOR_FILE_MISSING",
                file_path=path,
                image_role=role,
                symbol_name=sym,
                message=f"{role}-image blob missing for {path!r}.",
                remediation=(f"Ensure {path!r} exists at the {role}-image "
                             "snapshot or update image_role/file_path."),
            ))
        return tuple(out)
    lines = split_blob_lines(blob_text)
    count = len(lines)
    if count == 0 or anchor.end_line > count:
        out.append(
            AnchorViolation(
                code="ANCHOR_OUT_OF_BOUNDS",
                file_path=path,
                image_role=role,
                symbol_name=sym,
                message=(f"{role}-image anchor [{anchor.start_line}, "
                         f"{anchor.end_line}] for {sym!r} exceeds {path!r} "
                         f"line count {count}."),
                remediation=f"Clamp anchor bounds within 1..{count}.",
                details={
                    "start_line": anchor.start_line,
                    "end_line": anchor.end_line,
                    "line_count": count,
                },
            ))
        return tuple(out)
    enc_s = anchor.enclosing_start_line
    enc_e = anchor.enclosing_end_line
    if enc_e is not None and enc_e > count:
        out.append(
            AnchorViolation(
                code="ANCHOR_OUT_OF_BOUNDS",
                file_path=path,
                image_role=role,
                symbol_name=sym,
                message=(f"{role}-image enclosing span [{enc_s}, {enc_e}] for "
                         f"{sym!r} exceeds {path!r} line count {count}."),
                remediation=f"Clamp enclosing span within 1..{count}.",
                details={
                    "enclosing_start_line": enc_s,
                    "enclosing_end_line": enc_e,
                    "line_count": count,
                },
            ))
    if verify_symbol_token:
        window = "\n".join(lines[anchor.start_line - 1:anchor.end_line])
        if not contains_symbol_token(window, sym):
            out.append(
                AnchorViolation(
                    code="ANCHOR_SYMBOL_NOT_FOUND",
                    file_path=path,
                    image_role=role,
                    symbol_name=sym,
                    message=(f"Symbol {sym!r} not found in {role}-image "
                             f"{path!r} lines {anchor.start_line}.."
                             f"{anchor.end_line}."),
                    remediation=(f"Update lines {anchor.start_line}.."
                                 f"{anchor.end_line} or symbol_name to match "
                                 f"{path!r}."),
                    details={
                        "start_line": anchor.start_line,
                        "end_line": anchor.end_line,
                        "symbol_name": sym,
                    },
                ))
    return tuple(out)


def build_stateful_hunk_spans(
    diff_span: FileDiffLineSpans,
    *,
    default_ring: HunkRing = "ring1",
    hunk_rings: Mapping[int, HunkRing] | None = None,
) -> tuple[StatefulHunkSpan, ...]:
    """Converts `FileDiffLineSpans` into immutable `StatefulHunkSpan` items."""
    ring_map = dict(hunk_rings or {})
    known = {h.hunk_index for h in diff_span.hunks}
    unknown = sorted(idx for idx in ring_map if idx not in known)
    if unknown:
        raise ValueError(
            f"hunk_rings contains unknown hunk indices {unknown} for "
            f"{diff_span.canonical_path!r} (valid: {sorted(known)}).")
    return tuple(
        StatefulHunkSpan(
            file_path=diff_span.canonical_path,
            hunk_index=h.hunk_index,
            ring=ring_map.get(h.hunk_index, default_ring),
            old_path=diff_span.old_path,
            pre_removed_lines=h.pre_removed_lines,
            post_added_lines=h.post_added_lines,
            old_start=h.old_start,
            old_count=h.old_count,
            new_start=h.new_start,
            new_count=h.new_count,
            is_file_deletion=diff_span.is_deletion,
            enclosing_symbol=h.section_header,
        ) for h in diff_span.hunks)


class _BlobTextResolver:
    """Internal read-through cache over snapshot dicts or `CommitFileProvider`."""

    def __init__(
        self,
        *,
        pre_texts: Mapping[str, str | None] | None,
        post_texts: Mapping[str, str | None] | None,
        commit_provider: CommitFileProvider | None,
        commit_sha: str | None,
        max_blob_bytes: int,
    ) -> None:
        if commit_provider is not None and (commit_sha is None or
                                            not commit_sha.strip()):
            raise FormalGateError(
                "commit_provider was supplied without a non-empty commit_sha.",
                error_code="MISSING_COMMIT_SHA",
                remediation="Pass commit_sha alongside commit_provider.",
            )
        self._pre = (normalize_path_map(pre_texts, label="pre_texts")
                     if pre_texts is not None else None)
        self._post = (normalize_path_map(post_texts, label="post_texts")
                      if post_texts is not None else None)
        self._provider = commit_provider
        self._sha = commit_sha.strip() if commit_sha else None
        self._max_bytes = max_blob_bytes
        self._cache: dict[tuple[str, str], str | None] = {}

    def enabled_for(self, role: AnchorImageRole) -> bool:
        """Returns True if a text lookup source is configured for `role`."""
        if self._provider is not None:
            return True
        return (self._pre is not None) if role == "pre" else (self._post
                                                              is not None)

    def try_load(self, role: AnchorImageRole,
                 path: str) -> tuple[bool, str | None]:
        """Returns `(True, text_or_none)` if configured, else `(False, None)`."""
        if not self.enabled_for(role):
            return False, None
        return True, self.load(role, path)

    def load(self, role: AnchorImageRole, path: str) -> str | None:
        """Loads and caches pre/post blob text; absent map keys yield `None`."""
        norm = normalize_relative_path(path, label="blob_path")
        key = (role, norm)
        if key in self._cache:
            return self._cache[key]
        mapping = self._pre if role == "pre" else self._post
        if mapping is not None and (norm in mapping or self._provider is None):
            val = mapping.get(norm)
            self._cache[key] = val
            return val
        if self._provider is None or self._sha is None:
            raise FormalGateError(
                f"No text source configured for {role}-image {norm!r}.",
                error_code="MISSING_TEXT_SOURCE",
                remediation=f"Supply {role}_texts or a commit_provider.",
            )
        try:
            if role == "pre":
                val = self._provider.read_pre_image(self._sha,
                                                    norm,
                                                    max_bytes=self._max_bytes)
            else:
                val = self._provider.read_post_image(self._sha,
                                                     norm,
                                                     max_bytes=self._max_bytes)
        except CommitFileProviderError as exc:
            raise FormalGateError(
                f"Failed to load {role}-image {norm!r} at {self._sha}: {exc}",
                error_code=exc.error_code,
                remediation=exc.remediation,
                cause=exc,
            ) from exc
        self._cache[key] = val
        return val


__all__ = [
    "build_stateful_hunk_spans",
    "contains_symbol_token",
    "verify_anchor_against_text",
]
