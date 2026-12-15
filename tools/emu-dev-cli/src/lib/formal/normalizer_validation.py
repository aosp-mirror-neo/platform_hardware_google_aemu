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
"""Pure zero-I/O input validation and line-pair helpers for normalizers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Final

from core.errors import FormalGateError
from lib.formal.normalizer_types import (
    EMPTY_STR_MAP,
    ImportDeltaSummary,
    MAX_FULL_TOKENIZE_BYTES,
    NormalizationFallbackReason,
    NormalizationFallbackRecord,
    NormalizedTokenResult,
)

__PURE_ZERO_IO__: Final[bool] = True


def validate_max_bytes(max_bytes: int) -> int:
    """Validates the `max_bytes` byte ceiling (`>= 1`)."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
        raise FormalGateError(
            f"Invalid max_bytes={max_bytes!r}: expected positive int, got "
            f"{type(max_bytes).__name__}.",
            error_code="INVALID_MAX_BYTES",
            remediation="Pass a positive integer byte ceiling for max_bytes "
            f"(default {MAX_FULL_TOKENIZE_BYTES}).",
        )
    if max_bytes < 1:
        raise FormalGateError(
            f"Invalid max_bytes={max_bytes!r}: must be >= 1 byte.",
            error_code="INVALID_MAX_BYTES",
            remediation="Supply a positive integer max_bytes ceiling (e.g. "
            f"{MAX_FULL_TOKENIZE_BYTES}).",
        )
    return max_bytes


def extract_path_extension(rel_path: str) -> str:
    """Returns lower-cased trailing `.ext` (e.g. `.py`, `.cpp`), else `""`."""
    if not isinstance(rel_path, str):
        return ""
    norm = rel_path.replace("\\", "/")
    name = norm.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return ""
    return name[dot:].lower()


def split_blob_lines(text: str) -> tuple[str, ...]:
    """Splits text strictly on `\\n` (after `\\r\\n` -> `\\n`).

    Matches Git and downstream anchor span-remapper line numbering by never
    splitting on Unicode line separators such as `\\u2028` or `\\u2029`.
    """
    if not text:
        return ()
    normalized = text.replace("\r\n", "\n")
    parts = normalized.split("\n")
    if normalized.endswith("\n"):
        parts.pop()
    return tuple(parts)


def normalize_monotonic_line_pairs(
    raw_pairs: Iterable[tuple[int, int]],
    *,
    origin_line_count: int,
    candidate_line_count: int,
) -> tuple[tuple[int, int], ...]:
    """Clamps, deduplicates, and filters to monotonic non-decreasing pairs."""
    if origin_line_count <= 0 or candidate_line_count <= 0:
        return ()
    out: list[tuple[int, int]] = []
    prev_o, prev_c = 0, 0
    for o_ln, c_ln in raw_pairs:
        if not (1 <= o_ln <= origin_line_count and
                1 <= c_ln <= candidate_line_count):
            continue
        if o_ln < prev_o or c_ln < prev_c:
            continue
        if out and out[-1] == (o_ln, c_ln):
            continue
        out.append((o_ln, c_ln))
        prev_o, prev_c = o_ln, c_ln
    return tuple(out)


def make_fallback_result(
    *,
    language: str,
    reason: NormalizationFallbackReason,
    detail: str,
    remediation: str,
    origin_line: int | None = None,
    candidate_line: int | None = None,
    import_delta_summary: ImportDeltaSummary | None = None,
    pre_token_count: int = 0,
    post_token_count: int = 0,
    context: Mapping[str, str] = EMPTY_STR_MAP,
    diagnostics: Mapping[str, str] = EMPTY_STR_MAP,
) -> NormalizedTokenResult:
    """Constructs a consistent fail-closed `NormalizedTokenResult`."""
    record = NormalizationFallbackRecord(
        reason=reason,
        detail=detail,
        remediation=remediation,
        origin_line=origin_line,
        candidate_line=candidate_line,
        context=context,
    )
    return NormalizedTokenResult(
        language=language,
        fast_skip_allowed=False,
        fallback_reason=reason,
        fallback_record=record,
        aligned_token_line_pairs=(),
        import_delta_summary=import_delta_summary,
        pre_token_count=pre_token_count,
        post_token_count=post_token_count,
        diagnostics=diagnostics,
    )


def validate_blob_text(
    text: object,
    *,
    label: str,
    language: str,
    max_bytes: int,
    rel_path: str,
) -> tuple[str | None, NormalizedTokenResult | None]:
    """Validates blob type, encoding/NUL/CR hygiene, and UTF-8 byte ceiling."""
    ctx = {"rel_path": rel_path, "label": label}
    if not isinstance(text, str):
        return None, make_fallback_result(
            language=language,
            reason=NormalizationFallbackReason.INVALID_INPUT,
            detail=
            f"{rel_path}: {label} must be str, got {type(text).__name__}.",
            remediation="Decode file blob contents to UTF-8 str first.",
            context=ctx,
        )
    if "\x00" in text:
        return None, make_fallback_result(
            language=language,
            reason=NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
            detail=f"{rel_path}: {label} contains a NUL (\\x00) byte.",
            remediation="Ensure the file is valid UTF-8 text (not binary).",
            context=ctx,
        )
    try:
        byte_len = len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        return None, make_fallback_result(
            language=language,
            reason=NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
            detail=f"{rel_path}: {label} is not valid UTF-8 ({exc.reason}).",
            remediation="Re-save the file without lone UTF-16 surrogates.",
            context=ctx,
        )
    if byte_len > max_bytes:
        return None, make_fallback_result(
            language=language,
            reason=NormalizationFallbackReason.INPUT_TOO_LARGE,
            detail=f"{rel_path}: {label} ({byte_len} B) exceeds {max_bytes} B.",
            remediation="Run full formal verification for files > max_bytes.",
            context={
                **ctx,
                "byte_len": str(byte_len),
                "max_bytes": str(max_bytes),
            },
        )
    normalized = text.replace("\r\n", "\n")
    if "\r" in normalized:
        return None, make_fallback_result(
            language=language,
            reason=NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
            detail=f"{rel_path}: {label} contains standalone CR (\\r).",
            remediation="Normalize standalone CR line endings to LF or CRLF.",
            context=ctx,
        )
    return normalized, None


def validate_blob_pair(
    pre_text: object,
    post_text: object,
    *,
    language: str,
    max_bytes: int,
    rel_path: str,
) -> tuple[str, str, NormalizedTokenResult | None]:
    """Validates both pre and post blobs, returning `(pre, post, err)`."""
    pre_norm, err = validate_blob_text(pre_text,
                                       label="pre_text",
                                       language=language,
                                       max_bytes=max_bytes,
                                       rel_path=rel_path)
    if err is not None:
        return "", "", err
    post_norm, err = validate_blob_text(post_text,
                                        label="post_text",
                                        language=language,
                                        max_bytes=max_bytes,
                                        rel_path=rel_path)
    if err is not None:
        return "", "", err
    return pre_norm or "", post_norm or "", None


__all__ = (
    "extract_path_extension",
    "make_fallback_result",
    "normalize_monotonic_line_pairs",
    "split_blob_lines",
    "validate_blob_pair",
    "validate_blob_text",
    "validate_max_bytes",
)
