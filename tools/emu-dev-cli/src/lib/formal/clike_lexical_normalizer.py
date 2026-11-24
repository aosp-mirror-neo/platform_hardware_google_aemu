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
"""Pure zero-I/O table-driven lexical normalizer for C-like languages."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from lib.formal.clike_import_checker import (
    ImportBindingInvarianceChecker,
    ImportInvarianceOutcome,
)
from lib.formal.clike_lexical_profiles import (
    EXTENSION_TO_PROFILE,
    LANGUAGE_PROFILES,
)
from lib.formal.clike_lexical_scanner import (
    LexicalScanResult,
    scan_clike_tokens,
)
from lib.formal.clike_lexical_types import (
    DelimiterSpec,
    LanguageLexicalProfile,
    LexToken,
    OpaqueConstructToken,
)
from lib.formal.normalizer_types import (
    AlignedLinePair,
    ImportDeltaSummary,
    MAX_FULL_TOKENIZE_BYTES,
    NormalizationFallbackReason,
    NormalizationFallbackRecord,
    NormalizedTokenResult,
)
from lib.formal.normalizer_validation import (
    extract_path_extension,
    make_fallback_result,
    normalize_monotonic_line_pairs,
    validate_blob_pair,
    validate_blob_text,
    validate_max_bytes,
)

__PURE_ZERO_IO__: Final[bool] = True


def resolve_lexical_profile(
    *,
    rel_path: str = "",
    language: str | None = None,
) -> LanguageLexicalProfile | None:
    """Resolves a `LanguageLexicalProfile` by explicit language or suffix."""
    if language is not None:
        return LANGUAGE_PROFILES.get(language.strip().lower())
    if not rel_path:
        return None
    return EXTENSION_TO_PROFILE.get(extract_path_extension(rel_path))


def _mismatch_reason_for_token(
    tok: LexToken,) -> NormalizationFallbackReason | None:
    """Maps a mismatched token to a specific `NormalizationFallbackReason`."""
    if tok.kind == "asi_semi":
        return NormalizationFallbackReason.ASI_BOUNDARY_CHANGED
    if tok.kind == "opaque":
        if tok.opaque_kind == "preprocessor":
            return NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA
        if tok.opaque_kind == "regex_line":
            return NormalizationFallbackReason.REGEX_SENSITIVE_LINE_CHANGED
        return NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA
    return None


def _classify_token_mismatch(
    profile: LanguageLexicalProfile,
    pre_tokens: Sequence[LexToken],
    post_tokens: Sequence[LexToken],
    *,
    total_pre_tokens: int,
    total_post_tokens: int,
    path_label: str,
    import_summary: ImportDeltaSummary,
) -> NormalizedTokenResult:
    """Finds the first token delta and emits a structured fallback result."""
    common = min(len(pre_tokens), len(post_tokens))
    for idx in range(common):
        p_tok = pre_tokens[idx]
        q_tok = post_tokens[idx]
        if p_tok.as_comparable() != q_tok.as_comparable():
            reason = (_mismatch_reason_for_token(p_tok) or
                      _mismatch_reason_for_token(q_tok) or
                      NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED)
            return make_fallback_result(
                language=profile.name,
                reason=reason,
                detail=(f"{path_label}: normalized {profile.name} token "
                        f"mismatch at index {idx} (pre L{p_tok.line} "
                        f"{p_tok.kind}:{p_tok.opaque_kind or '-'} vs post "
                        f"L{q_tok.line} "
                        f"{q_tok.kind}:{q_tok.opaque_kind or '-'})."),
                remediation="Run full formal verification; the lexical token "
                "or opaque construct sequence changed.",
                origin_line=p_tok.line,
                candidate_line=q_tok.line,
                import_delta_summary=import_summary,
                pre_token_count=total_pre_tokens,
                post_token_count=total_post_tokens,
            )
    extra_tok = (pre_tokens[common]
                 if len(pre_tokens) > len(post_tokens) else post_tokens[common])
    reason = (_mismatch_reason_for_token(extra_tok) or
              NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED)
    o_ln = extra_tok.line if len(pre_tokens) > len(post_tokens) else None
    c_ln = extra_tok.line if len(post_tokens) > len(pre_tokens) else None
    return make_fallback_result(
        language=profile.name,
        reason=reason,
        detail=(f"{path_label}: normalized {profile.name} token count changed "
                f"({len(pre_tokens)} -> {len(post_tokens)})."),
        remediation="Run full formal verification; tokens were added or "
        "removed.",
        origin_line=o_ln,
        candidate_line=c_ln,
        import_delta_summary=import_summary,
        pre_token_count=total_pre_tokens,
        post_token_count=total_post_tokens,
    )


def _is_pair_monotonic_with_body(
    pair: tuple[int, int],
    body_pairs: Sequence[tuple[int, int]],
) -> bool:
    """Returns True when inserting `pair` does not invert any body pair."""
    po, pc = pair
    for bo, bc in body_pairs:
        if (bo < po and bc > pc) or (bo > po and bc < pc):
            return False
    return True


def _build_aligned_pairs(
    pre_body: Sequence[LexToken],
    post_body: Sequence[LexToken],
    pre_import_spans: Sequence[tuple[int, int]],
    post_import_spans: Sequence[tuple[int, int]],
    *,
    origin_line_count: int,
    candidate_line_count: int,
) -> tuple[tuple[int, int], ...]:
    """Combines import block anchors and 1-to-1 body token line mappings."""
    body_pairs: list[tuple[int, int]] = []
    for p_tok, q_tok in zip(pre_body, post_body):
        if p_tok.kind == "asi_semi":
            continue
        body_pairs.append((p_tok.line, q_tok.line))
        if p_tok.end_line != p_tok.line or q_tok.end_line != q_tok.line:
            body_pairs.append((p_tok.end_line, q_tok.end_line))
    raw = list(body_pairs)
    if pre_import_spans and post_import_spans:
        candidates = [(pre_import_spans[0][0], post_import_spans[0][0])]
        end_pair = (pre_import_spans[-1][1], post_import_spans[-1][1])
        if end_pair != candidates[0]:
            candidates.append(end_pair)
        # Insert import anchors only when they never invert any body token line
        # mapping (so late ES imports below body code never drop body pairs).
        for cand in candidates:
            if _is_pair_monotonic_with_body(cand, body_pairs):
                raw.append(cand)
    raw.sort()
    return normalize_monotonic_line_pairs(
        raw,
        origin_line_count=origin_line_count,
        candidate_line_count=candidate_line_count,
    )


@dataclass(frozen=True)
class CLikeLexicalNormalizer:
    """Table-driven pure zero-I/O normalizer for C/C++/Java/Kotlin/TS/JS/Go."""

    default_max_bytes: int = MAX_FULL_TOKENIZE_BYTES
    import_checker: ImportBindingInvarianceChecker = (
        ImportBindingInvarianceChecker())

    def __post_init__(self) -> None:
        validate_max_bytes(self.default_max_bytes)

    def scan(
        self,
        text: str,
        *,
        profile: LanguageLexicalProfile,
        rel_path: str = "",
        max_bytes: int | None = None,
    ) -> LexicalScanResult:
        """Validates and lexes one source blob into immutable tokens."""
        limit = validate_max_bytes(self.default_max_bytes if max_bytes is
                                   None else max_bytes)
        path_label = rel_path or f"<{profile.name}>"
        normalized, err = validate_blob_text(
            text,
            label="text",
            language=profile.name,
            max_bytes=limit,
            rel_path=path_label,
        )
        if err is not None:
            return LexicalScanResult(tokens=(),
                                     opaque_tokens=(),
                                     line_count=0,
                                     error=err)
        return scan_clike_tokens(normalized or "",
                                 profile,
                                 label="text",
                                 rel_path=path_label)

    def compare_blobs(
        self,
        pre_text: str,
        post_text: str,
        *,
        rel_path: str = "",
        language: str | None = None,
        profile: LanguageLexicalProfile | None = None,
        max_bytes: int | None = None,
    ) -> NormalizedTokenResult:
        """Compares two C-like source blobs and returns fast-skip eligibility."""
        limit = validate_max_bytes(self.default_max_bytes if max_bytes is
                                   None else max_bytes)
        active = (profile if profile is not None else resolve_lexical_profile(
            rel_path=rel_path, language=language))
        if active is None:
            label = language or rel_path or "<unknown>"
            return make_fallback_result(
                language="unknown",
                reason=NormalizationFallbackReason.UNSUPPORTED_LANGUAGE,
                detail=(f"No C-like lexical profile registered for "
                        f"{label!r}."),
                remediation="Use diff_token_normalizer for Python/YAML or run "
                "full verification for unsupported extensions.",
            )
        path_label = rel_path or f"<{active.name}>"

        norm_pre, norm_post, err = validate_blob_pair(pre_text,
                                                      post_text,
                                                      language=active.name,
                                                      max_bytes=limit,
                                                      rel_path=path_label)
        if err is not None:
            return err

        pre_scan = scan_clike_tokens(norm_pre,
                                     active,
                                     label="pre_text",
                                     rel_path=path_label)
        if pre_scan.error is not None:
            return pre_scan.error
        post_scan = scan_clike_tokens(norm_post,
                                      active,
                                      label="post_text",
                                      rel_path=path_label)
        if post_scan.error is not None:
            return post_scan.error

        total_pre = len(pre_scan.tokens)
        total_post = len(post_scan.tokens)
        imp: ImportInvarianceOutcome = self.import_checker.check(
            pre_scan.tokens, post_scan.tokens, active)
        if imp.failure_reason is not None:
            return make_fallback_result(
                language=active.name,
                reason=imp.failure_reason,
                detail=f"{path_label}: {imp.failure_detail}",
                remediation="Review import/include/side-effect changes with "
                "full formal verification.",
                origin_line=imp.origin_line,
                candidate_line=imp.candidate_line,
                import_delta_summary=imp.summary,
                pre_token_count=total_pre,
                post_token_count=total_post,
            )

        pre_comp = [t.as_comparable() for t in imp.pre_body_tokens]
        post_comp = [t.as_comparable() for t in imp.post_body_tokens]
        if pre_comp != post_comp:
            return _classify_token_mismatch(
                active,
                imp.pre_body_tokens,
                imp.post_body_tokens,
                total_pre_tokens=total_pre,
                total_post_tokens=total_post,
                path_label=path_label,
                import_summary=imp.summary,
            )

        pairs = _build_aligned_pairs(
            imp.pre_body_tokens,
            imp.post_body_tokens,
            imp.pre_import_spans,
            imp.post_import_spans,
            origin_line_count=pre_scan.line_count,
            candidate_line_count=post_scan.line_count,
        )
        return NormalizedTokenResult(
            language=active.name,
            fast_skip_allowed=True,
            aligned_token_line_pairs=pairs,
            import_delta_summary=imp.summary,
            pre_token_count=total_pre,
            post_token_count=total_post,
            diagnostics={
                "opaque_pre_count": str(len(pre_scan.opaque_tokens)),
                "opaque_post_count": str(len(post_scan.opaque_tokens)),
            },
        )


__all__ = (
    "AlignedLinePair",
    "CLikeLexicalNormalizer",
    "DelimiterSpec",
    "ImportBindingInvarianceChecker",
    "ImportInvarianceOutcome",
    "LanguageLexicalProfile",
    "LexicalScanResult",
    "NormalizationFallbackReason",
    "NormalizationFallbackRecord",
    "NormalizedTokenResult",
    "OpaqueConstructToken",
    "resolve_lexical_profile",
    "scan_clike_tokens",
)
