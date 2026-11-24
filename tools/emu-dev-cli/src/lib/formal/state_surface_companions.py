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
"""Pure zero-I/O companion header and hop-1 sibling carrier resolution."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final, Literal

from lib.commit_provider_types import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
)
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.dependency_graph_parsers import (
    COMPANION_HEADER_EXTENSIONS,
    CPP_SOURCE_EXTENSIONS,
    GO_EXTENSIONS,
    JVM_EXTENSIONS,
    extract_cpp_includes,
    join_repo_path,
    parent_dir,
    path_suffix,
)
from lib.formal.anchor_primitives import (
    normalize_path_map,
    normalize_relative_path,
)
from lib.formal.normalizer_types import MAX_FULL_TOKENIZE_BYTES
from lib.formal.state_surface_signals import detect_ring1_signals
from lib.formal.state_surface_tokens import extract_non_comment_lines
from lib.formal.state_surface_paths import is_test_path

__PURE_ZERO_IO__: Final[bool] = True

_CPP_HEADER_COMPANION_PROBERS: Final[frozenset[str]] = (
    CPP_SOURCE_EXTENSIONS | frozenset({".inl", ".inc"}))
_JVM_OR_GO_EXTENSIONS: Final[frozenset[str]] = JVM_EXTENSIONS | GO_EXTENSIONS


@dataclass(frozen=True)
class BlobPair:
    """Resolved pre/post text pair with fail-closed size/availability flags."""

    pre_text: str | None
    post_text: str | None
    oversize_blob: bool = False
    read_error: bool = False
    fail_closed_detail: str = ""


def _format_provider_error(exc: CommitFileProviderError) -> str:
    detail = f"[{exc.error_code}] {exc.message}"
    if isinstance(exc, BlobTooLargeError):
        detail = (f"{detail} (size_bytes={exc.size_bytes}, "
                  f"max_bytes={exc.max_bytes})")
    if exc.remediation:
        detail = f"{detail} Next step: {exc.remediation}"
    return detail


def _join_details(*parts: str) -> str:
    return "; ".join(dict.fromkeys(p.strip() for p in parts if p and p.strip()))


class SnapshotBlobReader:
    """Memoizing resolver over optional dicts and `CommitFileProvider`."""

    def __init__(
        self,
        *,
        commit_file_provider: CommitFileProvider | None,
        commit_sha: str | None,
        pre_texts: Mapping[str, str | None] | None,
        post_texts: Mapping[str, str | None] | None,
        max_bytes: int = MAX_FULL_TOKENIZE_BYTES,
    ) -> None:
        self._provider = commit_file_provider
        self._sha = commit_sha.strip() if commit_sha else None
        self._pre = (normalize_path_map(pre_texts, label="pre_texts")
                     if pre_texts is not None else None)
        self._post = (normalize_path_map(post_texts, label="post_texts")
                      if post_texts is not None else None)
        self._max_bytes = max_bytes
        self._blob_cache: dict[tuple[str, str], tuple[str | None, bool, bool,
                                                      str]] = {}
        self._carrier_cache: dict[str, tuple[tuple[str, ...], bool, str]] = {}

    @property
    def has_blob_source(self) -> bool:
        """Returns True when a provider+SHA or pre/post map was supplied."""
        return ((self._provider is not None and self._sha is not None) or
                self._pre is not None or self._post is not None)

    @property
    def max_bytes(self) -> int:
        """Returns configured UTF-8 byte cap for blob reads and scans."""
        return self._max_bytes

    @property
    def pre_map(self) -> Mapping[str, str | None] | None:
        """Returns normalized pre-image map when supplied."""
        return self._pre

    @property
    def post_map(self) -> Mapping[str, str | None] | None:
        """Returns normalized post-image map when supplied."""
        return self._post

    def _blob_byte_len(self, text: str | None) -> int:
        if text is None:
            return 0
        return len(text.encode("utf-8", errors="replace"))

    def _oversize_detail(self, norm_path: str, size_bytes: int) -> str:
        return (f"[BLOB_TOO_LARGE] {norm_path} exceeds byte cap "
                f"(size_bytes={size_bytes}, max_bytes={self._max_bytes}). "
                "Next step: Pass a larger max_tokenize_bytes cap or inspect "
                "the object size before loading its text.")

    def _read_one_detailed(
        self,
        role: Literal["pre", "post"],
        rel_path: str | None,
    ) -> tuple[str | None, bool, bool, str]:
        if role not in ("pre", "post"):
            raise ValueError(
                f"Invalid role={role!r}: expected 'pre' or 'post'.")
        if rel_path is None:
            return ("", False, False, "")
        norm_path = normalize_relative_path(rel_path, label="rel_path")
        cache_key = (role, norm_path)
        cached = self._blob_cache.get(cache_key)
        if cached is not None:
            return cached
        res = self._read_uncached(role, norm_path)
        self._blob_cache[cache_key] = res
        return res

    def read_one(
        self,
        role: Literal["pre", "post"],
        rel_path: str | None,
    ) -> tuple[str | None, bool, bool]:
        """Returns `(text, oversize, read_error)` for `(role, rel_path)`.

        When `rel_path is None` (addition pre-image or deletion post-image),
        returns `("", False, False)` so downstream normalizers receive a valid
        empty source image rather than failing closed on a missing side.
        """
        return self._read_one_detailed(role, rel_path)[:3]

    def _read_uncached(
        self,
        role: Literal["pre", "post"],
        norm_path: str,
    ) -> tuple[str | None, bool, bool, str]:
        mapping = self._pre if role == "pre" else self._post
        if mapping is not None and norm_path in mapping:
            val = mapping[norm_path]
            size = self._blob_byte_len(val)
            if size > self._max_bytes:
                return (None, True, False,
                        self._oversize_detail(norm_path, size))
            return (val, False, False, "")
        if self._provider is None or self._sha is None:
            return (None, False, False, "")
        try:
            if role == "pre":
                val = self._provider.read_pre_image(self._sha,
                                                    norm_path,
                                                    max_bytes=self._max_bytes)
            else:
                val = self._provider.read_post_image(self._sha,
                                                     norm_path,
                                                     max_bytes=self._max_bytes)
        except BlobTooLargeError as exc:
            return (None, True, False, _format_provider_error(exc))
        except CommitFileProviderError as exc:
            return (None, False, True, _format_provider_error(exc))
        size = self._blob_byte_len(val)
        if size > self._max_bytes:
            return (None, True, False, self._oversize_detail(norm_path, size))
        return (val, False, False, "")

    def read_pair(
        self,
        old_path: str | None,
        new_path: str | None,
    ) -> BlobPair:
        """Reads paired pre/post blobs across additions, deletions, renames."""
        pre_text, pre_over, pre_err, pre_detail = self._read_one_detailed(
            "pre", old_path)
        post_text, post_over, post_err, post_detail = self._read_one_detailed(
            "post", new_path)
        if self.has_blob_source:
            if (old_path is not None and pre_text is None and not pre_over and
                    not pre_err):
                pre_err = True
                pre_detail = (
                    f"[MISSING_BLOB] Pre-image blob for {old_path!r} is "
                    "missing (provider/map returned None). Next step: Ensure "
                    f"commit_sha and pre_texts contain {old_path!r}.")
            if (new_path is not None and post_text is None and not post_over and
                    not post_err):
                post_err = True
                post_detail = (
                    f"[MISSING_BLOB] Post-image blob for {new_path!r} is "
                    "missing (provider/map returned None). Next step: Ensure "
                    f"commit_sha and post_texts contain {new_path!r}.")
        return BlobPair(
            pre_text=pre_text,
            post_text=post_text,
            oversize_blob=(pre_over or post_over),
            read_error=(pre_err or post_err),
            fail_closed_detail=_join_details(pre_detail, post_detail),
        )

    def _stateful_dependency_paths(
        self,
        rel_path: str,
    ) -> tuple[frozenset[str], bool, str]:
        """Returns `(dep_paths, probe_error, detail)` for hop-1 probing."""
        if self._provider is None or self._sha is None:
            return (frozenset(), False, "")
        norm_path = normalize_relative_path(rel_path, label="rel_path")
        try:
            deps = self._provider.stateful_dependency_paths(
                self._sha,
                (norm_path,),
                max_hops=1,
                include_cap_marker=True,
                max_blob_bytes=self._max_bytes,
            )
            return (deps, False, "")
        except NotImplementedError:
            return (frozenset(), False, "")
        except CommitFileProviderError as exc:
            return (frozenset(), True, _format_provider_error(exc))

    def _glob_nonempty_files(
        self,
        pattern: str,
    ) -> tuple[tuple[str, ...], bool, str]:
        """Returns `(matched_paths, probe_error, detail)` for sibling globs."""
        if self._provider is None or self._sha is None:
            return ((), False, "")
        try:
            return (self._provider.glob_nonempty_files(self._sha,
                                                       pattern), False, "")
        except NotImplementedError:
            return ((), False, "")
        except CommitFileProviderError as exc:
            return ((), True, _format_provider_error(exc))

    def check_carrier(
        self,
        rel_path: str,
    ) -> tuple[tuple[str, ...], bool, str]:
        """Memoizes `(ring1_hits, fail_closed, detail)` for a companion."""
        norm_path = normalize_relative_path(rel_path, label="rel_path")
        cached = self._carrier_cache.get(norm_path)
        if cached is not None:
            return cached
        text, over, err, detail = self._read_one_detailed("post", norm_path)
        if text is None and not over and not err:
            text, over, err, detail = self._read_one_detailed("pre", norm_path)
        if over or err:
            res: tuple[tuple[str, ...], bool, str] = ((), True, detail)
            self._carrier_cache[norm_path] = res
            return res
        if text is None:
            res = ((), False, "")
            self._carrier_cache[norm_path] = res
            return res
        # NUL, >max_bytes, or unclosed `/*` yield None; fail closed.
        line_map = extract_non_comment_lines(text,
                                             norm_path,
                                             max_bytes=self._max_bytes)
        if line_map is None:
            res = (
                (),
                True,
                f"[INVALID_INPUT] Companion {norm_path!r} has NUL bytes, "
                f"exceeds {self._max_bytes} bytes, or has an unclosed block "
                "comment.",
            )
            self._carrier_cache[norm_path] = res
            return res
        hits = detect_ring1_signals(line_map, rel_path=norm_path)
        res = (hits, False, "")
        self._carrier_cache[norm_path] = res
        return res


def _cpp_companion_candidates(
    rel_path: str,
    pre_text: str | None,
    post_text: str | None,
) -> tuple[str, ...]:
    """Lists same-stem companion headers and relative `#include` targets."""
    ext = path_suffix(rel_path)
    if ext not in _CPP_HEADER_COMPANION_PROBERS:
        return ()
    stem = PurePosixPath(rel_path).stem
    base_dir = parent_dir(rel_path)
    cands: list[str] = []
    for hdr_ext in COMPANION_HEADER_EXTENSIONS:
        cand = f"{base_dir}/{stem}{hdr_ext}" if base_dir else f"{stem}{hdr_ext}"
        if cand != rel_path and cand not in cands:
            cands.append(cand)
    for blob in (post_text, pre_text):
        if not blob:
            continue
        for inc in extract_cpp_includes(blob):
            resolved = join_repo_path(base_dir, inc)
            if resolved and resolved != rel_path and resolved not in cands:
                cands.append(resolved)
    return tuple(cands)


def _is_eligible_jvm_or_go_sibling(
    path: str,
    base_dirs: set[str],
    exclude: set[str],
) -> bool:
    return (path not in exclude and parent_dir(path) in base_dirs and
            path_suffix(path) in _JVM_OR_GO_EXTENSIONS and
            not is_test_path(path))


def _package_sibling_candidates(
    rel_path: str,
    *,
    old_path: str | None,
    is_deletion: bool,
    reader: SnapshotBlobReader,
) -> tuple[tuple[str, ...], bool, bool, str]:
    """Resolves hop-1 same-dir `.kt`/`.java`/`.go` siblings and error info."""
    probe_paths = [
        p for p in (rel_path, old_path)
        if p and path_suffix(p) in _JVM_OR_GO_EXTENSIONS
    ]
    if not probe_paths:
        return ((), False, False, "")
    base_dirs = {parent_dir(p) for p in probe_paths}
    exclude = set(probe_paths)
    cands: list[str] = []
    cap_exceeded = False
    probe_error = False
    probe_details: list[str] = []

    def add_eligible(paths: Iterable[str]) -> None:
        for path in paths:
            if _is_eligible_jvm_or_go_sibling(path, base_dirs, exclude):
                cands.append(path)
                exclude.add(path)

    deps, dep_err, dep_detail = reader._stateful_dependency_paths(rel_path)
    probe_error |= dep_err
    if dep_detail:
        probe_details.append(dep_detail)
    if DEP_CAP_EXCEEDED in deps:
        cap_exceeded = True
    add_eligible(p for p in sorted(deps) if p != DEP_CAP_EXCEEDED)

    if is_deletion or (old_path is not None and old_path != rel_path):
        old_target = old_path or rel_path
        old_dir = parent_dir(old_target)
        glob_pat = f"{old_dir}/*" if old_dir else "*"
        globbed, glob_err, glob_detail = reader._glob_nonempty_files(glob_pat)
        probe_error |= glob_err
        if glob_detail:
            probe_details.append(glob_detail)
        add_eligible(sorted(globbed))

    for mapping in (reader.post_map, reader.pre_map):
        if mapping:
            add_eligible(sorted(mapping))
    return (tuple(cands), cap_exceeded, probe_error,
            _join_details(*probe_details))


def find_companion_or_sibling_carriers(
    rel_path: str,
    *,
    old_path: str | None = None,
    is_deletion: bool = False,
    pre_text: str | None,
    post_text: str | None,
    reader: SnapshotBlobReader,
) -> tuple[tuple[str, ...], tuple[str, ...], str]:
    """Checks paired C++ headers & hop-1 JVM/Go siblings for state carriers."""
    carriers: list[str] = []
    signals: list[str] = []
    details: list[str] = []
    cpp_cands = list(_cpp_companion_candidates(rel_path, pre_text, post_text))
    if old_path and old_path != rel_path:
        for cand in _cpp_companion_candidates(old_path, pre_text, None):
            if cand not in cpp_cands:
                cpp_cands.append(cand)
    sib_cands, cap_exceeded, probe_error, probe_detail = (
        _package_sibling_candidates(
            rel_path,
            old_path=old_path,
            is_deletion=is_deletion,
            reader=reader,
        ))
    if cap_exceeded:
        carriers.append(DEP_CAP_EXCEEDED)
        signals.append("companion_package_cap_exceeded")
        details.append(
            f"[{DEP_CAP_EXCEEDED}] Package dependency probe hit sibling cap "
            f"for {rel_path!r}.")
    if probe_error:
        signals.append("companion_dependency_probe_fail_closed")
        if probe_detail:
            details.append(probe_detail)

    for cand in (*cpp_cands, *sib_cands):
        hits, fail_closed, c_detail = reader.check_carrier(cand)
        if fail_closed:
            carriers.append(cand)
            if "companion_unreadable_fail_closed" not in signals:
                signals.append("companion_unreadable_fail_closed")
            if c_detail:
                details.append(c_detail)
            continue
        if hits:
            carriers.append(cand)
            for tag in hits:
                if tag not in signals:
                    signals.append(tag)
    return (tuple(carriers), tuple(signals), _join_details(*details))


__all__ = (
    "BlobPair",
    "SnapshotBlobReader",
    "find_companion_or_sibling_carriers",
)
