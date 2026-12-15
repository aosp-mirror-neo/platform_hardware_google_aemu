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
"""Pure zero-I/O indentation-preserving YAML normalizer (no PyYAML import)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from core.errors import FormalGateError
from lib.formal.normalizer_types import (
    AlignedLinePair,
    MAX_FULL_TOKENIZE_BYTES,
    NormalizationFallbackReason,
    NormalizationFallbackRecord,
    NormalizedTokenResult,
)
from lib.formal.normalizer_validation import (
    make_fallback_result,
    normalize_monotonic_line_pairs,
    validate_blob_pair,
    validate_blob_text,
    validate_max_bytes,
)
from lib.formal.yaml_line_scanner import YamlLogicalLine, scan_yaml_lines

__PURE_ZERO_IO__: Final[bool] = True


def _first_diff_lines(
    pre_items: Sequence[YamlLogicalLine],
    post_items: Sequence[YamlLogicalLine],
) -> tuple[int | None, int | None]:
    """Returns `(origin_line, candidate_line)` of the first line delta."""
    for p_ln, q_ln in zip(pre_items, post_items):
        if p_ln.as_indent_tuple() != q_ln.as_indent_tuple():
            return p_ln.line_no, q_ln.line_no
    if len(pre_items) > len(post_items):
        return pre_items[len(post_items)].line_no, None
    if len(post_items) > len(pre_items):
        return None, post_items[len(pre_items)].line_no
    return None, None


def _line_ref(o_ln: int | None, c_ln: int | None) -> str:
    """Formats a human-readable line reference for fallback diagnostics."""
    if o_ln is not None and c_ln is not None:
        return f"pre L{o_ln} / post L{c_ln}"
    if o_ln is not None:
        return f"pre L{o_ln}"
    if c_ln is not None:
        return f"post L{c_ln}"
    return "unknown line"


def _is_indicator_continuation(
    p_ln: YamlLogicalLine,
    p_prev: YamlLogicalLine,
    prev_was_cont: bool,
) -> bool:
    """True when a `-`/`?` line without `:` can continue `p_prev`'s scalar."""
    if not (p_prev.has_scalar_tail or
            prev_was_cont) or p_ln.is_doc_marker or not p_ln.tokens:
        return False
    first = p_ln.tokens[0]
    if not (first in ("-", "?") or
            (len(first) >= 4 and first[0] in ("-", "?") and
             first[1] == "(" and first.endswith(")") and first[2:-1].isdigit())):
        return False
    if any(tok == ":" or tok.startswith(":(") for tok in p_ln.tokens):
        return False
    return (p_ln.indent_col > p_prev.indent_col or
            (p_ln.indent_col == p_prev.indent_col and
             (p_prev.is_plain_continuation or prev_was_cont)))


def _classify_yaml_mismatch(
    pre_lines: Sequence[YamlLogicalLine],
    post_lines: Sequence[YamlLogicalLine],
    *,
    rel_path: str,
) -> NormalizedTokenResult:
    """Produces a specific, fail-closed `NormalizationFallbackReason`."""
    pre_docs = [ln for ln in pre_lines if ln.is_doc_marker]
    post_docs = [ln for ln in post_lines if ln.is_doc_marker]
    if ([ln.as_indent_tuple() for ln in pre_docs]
            != [ln.as_indent_tuple() for ln in post_docs]):
        o_ln, c_ln = _first_diff_lines(pre_docs, post_docs)
        return make_fallback_result(
            language="yaml",
            reason=NormalizationFallbackReason.YAML_DOCUMENT_MARKER_DELTA,
            detail=f"{rel_path}: YAML document markers/directives changed.",
            remediation="Review `---`/`...`/`%YAML`/`%TAG` marker changes.",
            origin_line=o_ln,
            candidate_line=c_ln,
            pre_token_count=len(pre_lines),
            post_token_count=len(post_lines),
        )

    pre_anc = [ln for ln in pre_lines if ln.has_anchor_or_alias]
    post_anc = [ln for ln in post_lines if ln.has_anchor_or_alias]
    if ([ln.as_indent_tuple() for ln in pre_anc]
            != [ln.as_indent_tuple() for ln in post_anc]):
        o_ln, c_ln = _first_diff_lines(pre_anc, post_anc)
        return make_fallback_result(
            language="yaml",
            reason=NormalizationFallbackReason.YAML_ANCHOR_OR_ALIAS_DELTA,
            detail=(f"{rel_path}: YAML anchor/alias/merge key changed at "
                    f"{_line_ref(o_ln, c_ln)}."),
            remediation="Review YAML `&`, `*`, or `<<:` changes.",
            origin_line=o_ln,
            candidate_line=c_ln,
            pre_token_count=len(pre_lines),
            post_token_count=len(post_lines),
        )

    pre_flows = [ln for ln in pre_lines if ln.has_flow]
    post_flows = [ln for ln in post_lines if ln.has_flow]
    if ([ln.as_indent_tuple() for ln in pre_flows]
            != [ln.as_indent_tuple() for ln in post_flows]):
        o_ln, c_ln = _first_diff_lines(pre_flows, post_flows)
        return make_fallback_result(
            language="yaml",
            reason=NormalizationFallbackReason.FLOW_COLLECTION_DELTA,
            detail=(f"{rel_path}: YAML flow collection changed at "
                    f"{_line_ref(o_ln, c_ln)}."),
            remediation="Audit YAML `{...}`/`[...]` flow collection edits.",
            origin_line=o_ln,
            candidate_line=c_ln,
            pre_token_count=len(pre_lines),
            post_token_count=len(post_lines),
        )

    for p_ln, q_ln in zip(pre_lines, post_lines):
        if p_ln.comparison_key() != q_ln.comparison_key():
            if (p_ln.is_doc_marker == q_ln.is_doc_marker and
                    p_ln.tokens == q_ln.tokens and
                    p_ln.indent_col != q_ln.indent_col):
                return make_fallback_result(
                    language="yaml",
                    reason=NormalizationFallbackReason.INDENTATION_MISMATCH,
                    detail=(f"{rel_path}: indent col shifted "
                            f"{p_ln.indent_col} -> {q_ln.indent_col} "
                            f"(pre L{p_ln.line_no} / post L{q_ln.line_no})."),
                    remediation="Audit YAML block indentation change.",
                    origin_line=p_ln.line_no,
                    candidate_line=q_ln.line_no,
                    pre_token_count=len(pre_lines),
                    post_token_count=len(post_lines),
                )
            return make_fallback_result(
                language="yaml",
                reason=NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
                detail=(f"{rel_path}: YAML line delta at pre L{p_ln.line_no} "
                        f"vs post L{q_ln.line_no}."),
                remediation="Run full verification for modified YAML tokens.",
                origin_line=p_ln.line_no,
                candidate_line=q_ln.line_no,
                pre_token_count=len(pre_lines),
                post_token_count=len(post_lines),
            )

    extra_o = (pre_lines[len(post_lines)].line_no
               if len(pre_lines) > len(post_lines) else None)
    extra_c = (post_lines[len(pre_lines)].line_no
               if len(post_lines) > len(pre_lines) else None)
    return make_fallback_result(
        language="yaml",
        reason=NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
        detail=(f"{rel_path}: YAML logical line count changed "
                f"({len(pre_lines)} -> {len(post_lines)})."),
        remediation="Run full verification for added/removed YAML lines.",
        origin_line=extra_o,
        candidate_line=extra_c,
        pre_token_count=len(pre_lines),
        post_token_count=len(post_lines),
    )


def _raise_gate_error_from_result(err: NormalizedTokenResult) -> None:
    """Raises `FormalGateError` preserving fallback reason and remediation."""
    rec = err.fallback_record
    code = (err.fallback_reason.value.upper()
            if err.fallback_reason is not None else "YAML_NORMALIZE_ERROR")
    detail = rec.detail if rec is not None else "YAML normalization failed."
    remediation = (rec.remediation if rec is not None else
                   "Inspect the YAML input and run full verification.")
    details = rec.to_dict() if rec is not None else {}
    raise FormalGateError(
        detail,
        error_code=code,
        remediation=remediation,
        details=details,
    )


@dataclass(frozen=True)
class YamlIndentationNormalizer:
    """Zero-I/O YAML indentation/comment normalizer using pure stdlib."""

    default_max_bytes: int = MAX_FULL_TOKENIZE_BYTES

    def __post_init__(self) -> None:
        validate_max_bytes(self.default_max_bytes)

    def normalize_lines(
        self,
        text: str,
        *,
        rel_path: str = "<yaml>",
        max_bytes: int | None = None,
    ) -> tuple[YamlLogicalLine, ...]:
        """Normalizes a single YAML blob into `(indent_col, tokens)` lines."""
        limit = validate_max_bytes(self.default_max_bytes if max_bytes is
                                   None else max_bytes)
        path_label = rel_path or "<yaml>"
        norm, err = validate_blob_text(text,
                                       label="text",
                                       language="yaml",
                                       max_bytes=limit,
                                       rel_path=path_label)
        if err is not None:
            _raise_gate_error_from_result(err)
        lines, _, scan_err = scan_yaml_lines(norm or "",
                                             label="text",
                                             rel_path=path_label)
        if scan_err is not None:
            _raise_gate_error_from_result(scan_err)
        return lines

    def compare_blobs(
        self,
        pre_text: str,
        post_text: str,
        *,
        rel_path: str = "<yaml>",
        max_bytes: int | None = None,
    ) -> NormalizedTokenResult:
        """Compares two YAML blobs strictly by `(indent_col, line_tokens)`."""
        limit = validate_max_bytes(self.default_max_bytes if max_bytes is
                                   None else max_bytes)
        path_label = rel_path or "<yaml>"

        norm_pre, norm_post, err = validate_blob_pair(pre_text,
                                                      post_text,
                                                      language="yaml",
                                                      max_bytes=limit,
                                                      rel_path=path_label)
        if err is not None:
            return err

        pre_lines, pre_count, pre_err = scan_yaml_lines(norm_pre,
                                                        label="pre_text",
                                                        rel_path=path_label)
        if pre_err is not None:
            return pre_err
        post_lines, post_count, post_err = scan_yaml_lines(norm_post,
                                                           label="post_text",
                                                           rel_path=path_label)
        if post_err is not None:
            return post_err

        pre_keys = [ln.comparison_key() for ln in pre_lines]
        post_keys = [ln.comparison_key() for ln in post_lines]
        if pre_keys != post_keys:
            return _classify_yaml_mismatch(pre_lines,
                                           post_lines,
                                           rel_path=path_label)

        prev_was_cont = False
        for idx, (p_ln, q_ln) in enumerate(zip(pre_lines, post_lines)):
            if idx == 0:
                continue
            p_prev = pre_lines[idx - 1]
            q_prev = post_lines[idx - 1]
            is_cont = (p_ln.is_plain_continuation and
                       (p_prev.has_scalar_tail or prev_was_cont)
                      ) or _is_indicator_continuation(
                          p_ln, p_prev, prev_was_cont)
            if not is_cont:
                prev_was_cont = False
                continue
            prev_was_cont = True
            if (p_ln.preceding_blank_lines != q_ln.preceding_blank_lines or
                    p_ln.preceded_by_comment != q_ln.preceded_by_comment or
                    p_prev.has_trailing_comment != q_prev.has_trailing_comment):
                return make_fallback_result(
                    language="yaml",
                    reason=NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
                    detail=(f"{path_label}: blank-line or comment delta inside "
                            f"multi-line plain scalar at pre L{p_ln.line_no} / "
                            f"post L{q_ln.line_no}."),
                    remediation="Run full review when blanks or `#` comments "
                    "change inside multi-line YAML scalars.",
                    origin_line=p_ln.line_no,
                    candidate_line=q_ln.line_no,
                    pre_token_count=len(pre_lines),
                    post_token_count=len(post_lines),
                )

        pairs = normalize_monotonic_line_pairs(
            ((p.line_no, q.line_no) for p, q in zip(pre_lines, post_lines)),
            origin_line_count=pre_count,
            candidate_line_count=post_count,
        )
        return NormalizedTokenResult(
            language="yaml",
            fast_skip_allowed=True,
            aligned_token_line_pairs=pairs,
            pre_token_count=len(pre_lines),
            post_token_count=len(post_lines),
        )


__all__ = (
    "AlignedLinePair",
    "NormalizationFallbackReason",
    "NormalizationFallbackRecord",
    "NormalizedTokenResult",
    "YamlIndentationNormalizer",
    "YamlLogicalLine",
)
