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
"""Pure zero-I/O stdlib `ast.parse` Python token/structure normalizer."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from lib.formal.normalizer_types import (
    AlignedLinePair,
    ImportBinding,
    ImportDeltaSummary,
    LanguageNormalizerProtocol,
    MAX_FULL_TOKENIZE_BYTES,
    NormalizationFallbackReason,
    NormalizationFallbackRecord,
    NormalizedTokenResult,
)
from lib.formal.normalizer_validation import (
    make_fallback_result,
    normalize_monotonic_line_pairs,
    split_blob_lines,
    validate_blob_pair,
    validate_max_bytes,
)
from lib.formal.python_ast_imports import (
    all_ast_import_keys,
    all_ast_imported_modules,
    append_import_slot_pairs,
    check_import_slots,
    collect_referenced_names,
    partition_module_body,
)
from lib.formal.python_ast_signature import (
    MAX_AST_DEPTH,
    canonical_ast_value,
    collect_parallel_line_pairs,
    count_ast_nodes,
    extract_coding_cookie_with_line,
    flatten_simple_stmt_signatures,
    parse_python_blob,
    references_dunder_doc,
)

__PURE_ZERO_IO__: Final[bool] = True


def _is_barrel_module(path_label: str, pre_stmts: Sequence[ast.stmt]) -> bool:
    """Returns True for `__init__.py`, `.pyi` stubs, or empty-body barrels."""
    basename = path_label.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return (basename == "__init__.py" or basename.endswith(".pyi") or
            not pre_stmts)


@dataclass(frozen=True)
class PythonAstNormalizer:
    """Zero-I/O stdlib `ast.parse` normalizer for Python source files."""

    default_max_bytes: int = MAX_FULL_TOKENIZE_BYTES

    def __post_init__(self) -> None:
        validate_max_bytes(self.default_max_bytes)

    def compare_blobs(
        self,
        pre_text: str,
        post_text: str,
        *,
        rel_path: str = "<python>",
        max_bytes: int | None = None,
    ) -> NormalizedTokenResult:
        """Compares two Python blobs via docstring-stripped AST isomorphism."""
        limit = validate_max_bytes(self.default_max_bytes if max_bytes is
                                   None else max_bytes)
        path_label = rel_path or "<python>"

        norm_pre, norm_post, err = validate_blob_pair(pre_text,
                                                      post_text,
                                                      language="python",
                                                      max_bytes=limit,
                                                      rel_path=path_label)
        if err is not None:
            return err

        pre_cookie, pre_ck_ln = extract_coding_cookie_with_line(norm_pre)
        post_cookie, post_ck_ln = extract_coding_cookie_with_line(norm_post)
        if pre_cookie != post_cookie:
            return make_fallback_result(
                language="python",
                reason=NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
                detail=(f"{path_label}: PEP 263 coding cookie changed "
                        f"{pre_cookie!r} -> {post_cookie!r}."),
                remediation="Run full review when changing encoding cookies.",
                origin_line=pre_ck_ln,
                candidate_line=post_ck_ln,
            )

        pre_tree, err = parse_python_blob(norm_pre,
                                          rel_path=path_label,
                                          label="pre_text")
        if err is not None:
            return err
        post_tree, err = parse_python_blob(norm_post,
                                           rel_path=path_label,
                                           label="post_text")
        if err is not None:
            return err
        assert pre_tree is not None and post_tree is not None

        pre_count = count_ast_nodes(pre_tree)
        post_count = count_ast_nodes(post_tree)
        pre_mods = all_ast_imported_modules(pre_tree)
        post_mods = all_ast_imported_modules(post_tree)
        strip_doc = not (references_dunder_doc(pre_tree) or
                         references_dunder_doc(post_tree))
        pre_part = partition_module_body(pre_tree.body,
                                         strip_docstrings=strip_doc)
        post_part = partition_module_body(post_tree.body,
                                          strip_docstrings=strip_doc)

        if (pre_part.misplaced_future_line is not None or
                post_part.misplaced_future_line is not None):
            return make_fallback_result(
                language="python",
                reason=NormalizationFallbackReason.SYNTAX_ERROR,
                detail=(f"{path_label}: `from __future__` import must occur "
                        "at the beginning of the module."),
                remediation="Move `from __future__` imports before all other "
                "statements and imports.",
                origin_line=pre_part.misplaced_future_line,
                candidate_line=post_part.misplaced_future_line,
                pre_token_count=pre_count,
                post_token_count=post_count,
            )

        if (pre_part.futures != post_part.futures or
                pre_part.future_alias_order != post_part.future_alias_order):
            pre_f, post_f = (
                (list(pre_part.future_alias_order),
                 list(post_part.future_alias_order))
                if pre_part.futures == post_part.futures else
                (list(pre_part.futures), list(post_part.futures)))
            return make_fallback_result(
                language="python",
                reason=NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
                detail=(f"{path_label}: __future__ imports changed "
                        f"{pre_f!r} -> {post_f!r}."),
                remediation="Review changes to `from __future__` directives.",
                pre_token_count=pre_count,
                post_token_count=post_count,
            )

        try:
            pre_doc_sig = (None if strip_doc or
                           pre_part.module_docstring is None else
                           canonical_ast_value(pre_part.module_docstring,
                                               strip_docstrings=False))
            post_doc_sig = (None if strip_doc or
                            post_part.module_docstring is None else
                            canonical_ast_value(post_part.module_docstring,
                                                strip_docstrings=False))
            pre_sigs = [
                canonical_ast_value(s, strip_docstrings=strip_doc)
                for s in pre_part.non_imports
            ]
            post_sigs = [
                canonical_ast_value(s, strip_docstrings=strip_doc)
                for s in post_part.non_imports
            ]
        except RecursionError:
            return _recursion_fallback(path_label, pre_count, post_count)

        if pre_doc_sig != post_doc_sig or pre_sigs != post_sigs:
            pre_keys = all_ast_import_keys(pre_tree)
            post_keys = all_ast_import_keys(post_tree)
            return _classify_ast_mismatch(
                path_label=path_label,
                pre_stmts=pre_part.non_imports,
                post_stmts=post_part.non_imports,
                pre_sigs=pre_sigs,
                post_sigs=post_sigs,
                pre_all_mods=pre_mods,
                post_all_mods=post_mods,
                imports_equal=(pre_keys == post_keys),
                strip_docstrings=strip_doc,
                pre_count=pre_count,
                post_count=post_count,
                pre_doc=None if strip_doc else pre_part.module_docstring,
                post_doc=None if strip_doc else post_part.module_docstring,
                doc_mismatch=(pre_doc_sig != post_doc_sig),
            )

        body_refs, dyn_all = collect_referenced_names(pre_part.non_imports)
        strict_exports = dyn_all or _is_barrel_module(path_label,
                                                      pre_part.non_imports)
        outcome = check_import_slots(
            pre_part.slots,
            post_part.slots,
            body_refs,
            strict_exports,
            pre_mods,
            post_mods,
        )
        if outcome.fallback_reason is not None:
            return make_fallback_result(
                language="python",
                reason=outcome.fallback_reason,
                detail=f"{path_label}: {outcome.detail}",
                remediation="Revert added/changed import bindings or run "
                "full verification.",
                origin_line=outcome.origin_line,
                candidate_line=outcome.candidate_line,
                import_delta_summary=outcome.summary,
                pre_token_count=pre_count,
                post_token_count=post_count,
            )

        raw_pairs: list[tuple[int, int]] = []
        try:
            if (not strip_doc and pre_part.module_docstring is not None and
                    post_part.module_docstring is not None):
                doc_pairs: list[tuple[int, int]] = []
                collect_parallel_line_pairs(pre_part.module_docstring,
                                            post_part.module_docstring,
                                            doc_pairs,
                                            strip_docstrings=False)
                doc_pairs.sort()
                raw_pairs.extend(doc_pairs)
            for idx, stmt in enumerate(pre_part.non_imports):
                append_import_slot_pairs(pre_part.slots[idx],
                                         post_part.slots[idx], raw_pairs)
                stmt_pairs: list[tuple[int, int]] = []
                collect_parallel_line_pairs(stmt,
                                            post_part.non_imports[idx],
                                            stmt_pairs,
                                            strip_docstrings=strip_doc)
                stmt_pairs.sort()
                raw_pairs.extend(stmt_pairs)
        except RecursionError:
            return _recursion_fallback(path_label, pre_count, post_count)
        append_import_slot_pairs(pre_part.slots[-1], post_part.slots[-1],
                                 raw_pairs)

        aligned = normalize_monotonic_line_pairs(
            raw_pairs,
            origin_line_count=len(split_blob_lines(norm_pre)),
            candidate_line_count=len(split_blob_lines(norm_post)),
        )
        return NormalizedTokenResult(
            language="python",
            fast_skip_allowed=True,
            aligned_token_line_pairs=aligned,
            import_delta_summary=outcome.summary,
            pre_token_count=pre_count,
            post_token_count=post_count,
        )


def _recursion_fallback(
    path_label: str,
    pre_count: int,
    post_count: int,
) -> NormalizedTokenResult:
    """Returns a standardized `RECURSION_ERROR` fail-closed result."""
    return make_fallback_result(
        language="python",
        reason=NormalizationFallbackReason.RECURSION_ERROR,
        detail=f"{path_label}: AST depth exceeded {MAX_AST_DEPTH}.",
        remediation="Reduce nesting depth or run full verification.",
        pre_token_count=pre_count,
        post_token_count=post_count,
    )


def _classify_ast_mismatch(
    *,
    path_label: str,
    pre_stmts: Sequence[ast.stmt],
    post_stmts: Sequence[ast.stmt],
    pre_sigs: Sequence[Any],
    post_sigs: Sequence[Any],
    pre_all_mods: frozenset[str],
    post_all_mods: frozenset[str],
    imports_equal: bool,
    strip_docstrings: bool,
    pre_count: int,
    post_count: int,
    pre_doc: ast.stmt | None = None,
    post_doc: ast.stmt | None = None,
    doc_mismatch: bool = False,
) -> NormalizedTokenResult:
    """Selects exact fallback reason when non-import ASTs diverge."""
    added_mods = post_all_mods - pre_all_mods
    summary = ImportDeltaSummary(
        pre_modules=pre_all_mods,
        post_modules=post_all_mods,
        added_modules=added_mods,
        removed_modules=pre_all_mods - post_all_mods,
        is_invariant=(not added_mods and pre_all_mods == post_all_mods and
                      imports_equal),
    )
    o_ln: int | None = None
    c_ln: int | None = None
    if doc_mismatch:
        if pre_doc is not None:
            o_ln = max(1, int(getattr(pre_doc, "lineno", 1)))
        elif pre_stmts:
            o_ln = max(1, int(getattr(pre_stmts[0], "lineno", 1)))
        if post_doc is not None:
            c_ln = max(1, int(getattr(post_doc, "lineno", 1)))
        elif post_stmts:
            c_ln = max(1, int(getattr(post_stmts[0], "lineno", 1)))
    else:
        for p_stmt, q_stmt, p_sig, q_sig in zip(pre_stmts, post_stmts,
                                                pre_sigs, post_sigs):
            if p_sig != q_sig:
                o_ln = max(1, int(getattr(p_stmt, "lineno", 1)))
                c_ln = max(1, int(getattr(q_stmt, "lineno", 1)))
                break
        if o_ln is None and len(pre_stmts) != len(post_stmts):
            if len(pre_stmts) > len(post_stmts):
                o_ln = max(
                    1, int(getattr(pre_stmts[len(post_stmts)], "lineno", 1)))
            else:
                c_ln = max(
                    1, int(getattr(post_stmts[len(pre_stmts)], "lineno", 1)))

    if added_mods:
        return make_fallback_result(
            language="python",
            reason=NormalizationFallbackReason.IMPORT_EXPANSION,
            detail=(f"{path_label}: added imported module(s): "
                    f"{', '.join(sorted(added_mods))}."),
            remediation="Run full formal verification for added imports.",
            origin_line=o_ln,
            candidate_line=c_ln,
            import_delta_summary=summary,
            pre_token_count=pre_count,
            post_token_count=post_count,
        )

    if not doc_mismatch:
        try:
            pre_flat = flatten_simple_stmt_signatures(
                pre_stmts, strip_docstrings=strip_docstrings)
            post_flat = flatten_simple_stmt_signatures(
                post_stmts, strip_docstrings=strip_docstrings)
        except RecursionError:
            return _recursion_fallback(path_label, pre_count, post_count)
        if pre_flat == post_flat:
            return make_fallback_result(
                language="python",
                reason=NormalizationFallbackReason.INDENTATION_MISMATCH,
                detail=f"{path_label}: INDENT/DEDENT block-scope shift detected.",
                remediation="Audit control-flow nesting change via full review.",
                origin_line=o_ln,
                candidate_line=c_ln,
                import_delta_summary=summary,
                pre_token_count=pre_count,
                post_token_count=post_count,
            )

    return make_fallback_result(
        language="python",
        reason=NormalizationFallbackReason.AST_STRUCTURE_CHANGED,
        detail=f"{path_label}: executable Python AST differs.",
        remediation="Run full formal verification; diff cannot fast-skip.",
        origin_line=o_ln,
        candidate_line=c_ln,
        import_delta_summary=summary,
        pre_token_count=pre_count,
        post_token_count=post_count,
    )


__all__ = (
    "AlignedLinePair",
    "ImportBinding",
    "ImportDeltaSummary",
    "LanguageNormalizerProtocol",
    "MAX_FULL_TOKENIZE_BYTES",
    "NormalizationFallbackReason",
    "NormalizationFallbackRecord",
    "NormalizedTokenResult",
    "PythonAstNormalizer",
)
