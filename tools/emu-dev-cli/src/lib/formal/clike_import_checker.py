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
"""Pure zero-I/O import binding invariance checker for C-like languages."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Final

from lib.formal.clike_import_extractors import (
    ImportExtractionResult,
    extract_clike_imports,
    freeze_line_spans,
)
from lib.formal.clike_lexical_types import LanguageLexicalProfile, LexToken
from lib.formal.normalizer_types import (
    ImportBinding,
    ImportDeltaSummary,
    NormalizationFallbackReason,
)

__PURE_ZERO_IO__: Final[bool] = True

_TS_INTERP_IDENT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:[^\W\d]|\$)[\w$]*")
_KOTLIN_INTERP_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"[^\W\d]\w*")
_KOTLIN_BACKTICK_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"`([^`\n]+)`")
_KOTLIN_COMPONENT_RE: Final[re.Pattern[str]] = re.compile(
    r"^component[1-9]\d*$")
# Kotlin operator, delegate, and iteration convention names invoked implicitly
# via syntax (`+`, `[]`, `by`, `in`, `for`) without spelling the identifier.
_KOTLIN_CONVENTION_NAMES: Final[frozenset[str]] = frozenset({
    "compareTo",
    "contains",
    "dec",
    "div",
    "divAssign",
    "equals",
    "get",
    "getValue",
    "hasNext",
    "inc",
    "invoke",
    "iterator",
    "minus",
    "minusAssign",
    "mod",
    "modAssign",
    "next",
    "not",
    "plus",
    "plusAssign",
    "provideDelegate",
    "rangeTo",
    "rangeUntil",
    "rem",
    "remAssign",
    "set",
    "setValue",
    "times",
    "timesAssign",
    "unaryMinus",
    "unaryPlus",
})


@dataclass(frozen=True)
class ImportInvarianceOutcome:
    """Deep-frozen outcome of comparing pre and post static import bindings."""

    summary: ImportDeltaSummary
    pre_body_tokens: tuple[LexToken, ...]
    post_body_tokens: tuple[LexToken, ...]
    pre_import_spans: tuple[tuple[int, int], ...]
    post_import_spans: tuple[tuple[int, int], ...]
    failure_reason: NormalizationFallbackReason | None = None
    failure_detail: str = ""
    origin_line: int | None = None
    candidate_line: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "pre_body_tokens", tuple(self.pre_body_tokens))
        object.__setattr__(self, "post_body_tokens",
                           tuple(self.post_body_tokens))
        object.__setattr__(
            self, "pre_import_spans",
            freeze_line_spans(self.pre_import_spans, label="pre_import_spans"))
        object.__setattr__(
            self, "post_import_spans",
            freeze_line_spans(self.post_import_spans,
                              label="post_import_spans"))


def _norm_ident(name: str, *, is_kotlin: bool) -> str:
    """Strips surrounding Kotlin backticks so `` `Foo` `` equals `Foo`."""
    if is_kotlin and len(name) >= 2 and name[0] == "`" and name[-1] == "`":
        return name[1:-1]
    return name


def _is_kotlin_convention_name(name: str) -> bool:
    return (name in _KOTLIN_CONVENTION_NAMES or
            bool(_KOTLIN_COMPONENT_RE.match(name)))


def _duplicate_local_aliases(
    bindings: Sequence[ImportBinding],
    *,
    is_kotlin: bool,
) -> dict[str, tuple[tuple[str, str], ...]]:
    grouped: dict[str, list[tuple[str, str]]] = {}
    for b in bindings:
        if b.is_side_effect or b.is_wildcard or not b.local_alias:
            continue
        key = _norm_ident(b.local_alias, is_kotlin=is_kotlin)
        sym = _norm_ident(b.symbol, is_kotlin=is_kotlin)
        grouped.setdefault(key, []).append((b.module, sym))
    return {
        alias: tuple(items)
        for alias, items in grouped.items()
        if len(set(items)) > 1
    }


def _collect_body_idents(
    tokens: Sequence[LexToken],
    profile: LanguageLexicalProfile,
) -> frozenset[str]:
    """Collects direct and interpolated identifier references from body."""
    is_kotlin = profile.import_family == "kotlin"
    is_ts_js = profile.import_family == "ts_js"
    idents: set[str] = set()
    for tok in tokens:
        if tok.kind == "ident":
            idents.add(_norm_ident(tok.value, is_kotlin=is_kotlin))
        elif (is_ts_js and tok.kind == "opaque" and
              tok.opaque_kind == "template_literal" and "${" in tok.value):
            idents.update(_TS_INTERP_IDENT_RE.findall(tok.value))
        elif is_kotlin and "$" in tok.value and tok.kind in ("string",
                                                             "opaque"):
            idents.update(_KOTLIN_INTERP_IDENT_RE.findall(tok.value))
            idents.update(_KOTLIN_BACKTICK_IDENT_RE.findall(tok.value))
    return frozenset(idents)


def _ts_runtime_module_partition(
    bindings: Sequence[ImportBinding],
) -> tuple[tuple[str, frozenset[str]], ...]:
    """Partitions runtime ESM modules into buckets separated by side-effects."""
    parts: list[tuple[str, frozenset[str]]] = []
    bucket: set[str] = set()
    for b in bindings:
        if b.is_side_effect:
            parts.append((b.module, frozenset(bucket)))
            bucket.clear()
        elif not b.is_type_only:
            bucket.add(b.module)
    parts.append(("", frozenset(bucket)))
    return tuple(parts)


def _check_cpp_includes(
    pre_ex: ImportExtractionResult,
    post_ex: ImportExtractionResult,
    pre_mods: frozenset[str],
    post_mods: frozenset[str],
    pre_se: frozenset[str],
    post_se: frozenset[str],
) -> ImportInvarianceOutcome | None:
    pre_seq = [target for _, target in pre_ex.raw_includes]
    post_seq = [target for _, target in post_ex.raw_includes]
    if pre_seq == post_seq:
        return None
    common = min(len(pre_ex.raw_includes), len(post_ex.raw_includes))
    o_ln: int | None = None
    c_ln: int | None = None
    for (pln, pt), (qln, qt) in zip(pre_ex.raw_includes, post_ex.raw_includes):
        if pt != qt:
            o_ln, c_ln = pln, qln
            break
    else:
        if len(pre_ex.raw_includes) > common:
            o_ln = pre_ex.raw_includes[common][0]
        if len(post_ex.raw_includes) > common:
            c_ln = post_ex.raw_includes[common][0]
    added_b = tuple((t, "#include", t) for t in sorted(post_mods - pre_mods))
    removed_b = tuple((t, "#include", t) for t in sorted(pre_mods - post_mods))
    summary = ImportDeltaSummary(
        pre_modules=pre_mods,
        post_modules=post_mods,
        added_modules=post_mods - pre_mods,
        removed_modules=pre_mods - post_mods,
        added_side_effect_imports=post_se - pre_se,
        removed_side_effect_imports=pre_se - post_se,
        added_bindings=added_b,
        removed_bindings=removed_b,
        is_invariant=False,
        detail="#include directive order or targets changed.",
    )
    return ImportInvarianceOutcome(
        summary=summary,
        pre_body_tokens=pre_ex.body_tokens,
        post_body_tokens=post_ex.body_tokens,
        pre_import_spans=pre_ex.import_line_spans,
        post_import_spans=post_ex.import_line_spans,
        failure_reason=NormalizationFallbackReason.
        PREPROCESSOR_OR_INCLUDE_DELTA,
        failure_detail="#include directive set/order changed.",
        origin_line=o_ln,
        candidate_line=c_ln,
    )


@dataclass(frozen=True)
class ImportBindingInvarianceChecker:
    """Verifies non-expanding, binding-invariant static imports across blobs."""

    def check(
        self,
        pre_tokens: Sequence[LexToken],
        post_tokens: Sequence[LexToken],
        profile: LanguageLexicalProfile,
    ) -> ImportInvarianceOutcome:
        """Checks import parity and strips verified top-level imports."""
        pre_ex = extract_clike_imports(pre_tokens, profile)
        post_ex = extract_clike_imports(post_tokens, profile)

        if pre_ex.malformed_line is not None or post_ex.malformed_line is not None:
            detail = pre_ex.malformed_detail or post_ex.malformed_detail
            return ImportInvarianceOutcome(
                summary=ImportDeltaSummary(is_invariant=False, detail=detail),
                pre_body_tokens=pre_ex.body_tokens,
                post_body_tokens=post_ex.body_tokens,
                pre_import_spans=pre_ex.import_line_spans,
                post_import_spans=post_ex.import_line_spans,
                failure_reason=NormalizationFallbackReason.SYNTAX_ERROR,
                failure_detail=detail,
                origin_line=pre_ex.malformed_line,
                candidate_line=post_ex.malformed_line,
            )

        pre_mods = frozenset(b.module for b in pre_ex.bindings)
        post_mods = frozenset(b.module for b in post_ex.bindings)
        pre_se_seq = [b.module for b in pre_ex.bindings if b.is_side_effect]
        post_se_seq = [b.module for b in post_ex.bindings if b.is_side_effect]
        pre_se = frozenset(pre_se_seq)
        post_se = frozenset(post_se_seq)

        if profile.import_family == "cpp":
            cpp_fail = _check_cpp_includes(pre_ex, post_ex, pre_mods, post_mods,
                                           pre_se, post_se)
            if cpp_fail is not None:
                return cpp_fail

        added_se = post_se - pre_se
        removed_se = pre_se - post_se
        pre_map = {b.semantic_key(): b for b in pre_ex.bindings}
        post_map = {b.semantic_key(): b for b in post_ex.bindings}
        added_b = [b for k, b in post_map.items() if k not in pre_map]
        removed_b = [b for k, b in pre_map.items() if k not in post_map]
        is_kotlin = profile.import_family == "kotlin"
        body_idents = _collect_body_idents(
            (*pre_ex.body_tokens, *post_ex.body_tokens), profile)

        reason: NormalizationFallbackReason | None = None
        detail = ""
        origin_ln: int | None = None
        cand_ln: int | None = None

        if pre_se_seq != post_se_seq:
            reason = NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA
            detail = (f"Side-effect import changed or reordered "
                      f"(added={sorted(added_se)}, removed={sorted(removed_se)}"
                      ").")
            cand_ln = next(
                (b.line for b in post_ex.bindings if b.is_side_effect), None)
            origin_ln = next(
                (b.line for b in pre_ex.bindings if b.is_side_effect), None)
        elif not post_mods.issubset(pre_mods):
            added_m = sorted(post_mods - pre_mods)
            reason = NormalizationFallbackReason.IMPORT_EXPANSION
            detail = f"Expanded imported modules: {', '.join(added_m)}."
            cand_ln = next(
                (b.line for b in post_ex.bindings if b.module in added_m), None)
        elif (profile.import_family == "ts_js" and
              _ts_runtime_module_partition(pre_ex.bindings)
              != _ts_runtime_module_partition(post_ex.bindings)):
            reason = NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA
            detail = ("Runtime ES/TS import changed or crossed a side-effect "
                      "import barrier.")
            origin_ln = next(
                (b.line for b in pre_ex.bindings if not b.is_type_only), None)
            cand_ln = next(
                (b.line for b in post_ex.bindings if not b.is_type_only), None)
        elif added_b:
            first = added_b[0]
            reason = NormalizationFallbackReason.IMPORT_BINDING_CHANGED
            detail = (f"Added import binding {first.binding_triple()!r} "
                      f"at L{first.line}.")
            cand_ln = first.line
        else:
            for b in removed_b:
                norm_alias = _norm_ident(b.local_alias, is_kotlin=is_kotlin)
                if b.is_wildcard:
                    reason = NormalizationFallbackReason.IMPORT_BINDING_CHANGED
                    detail = f"Removed wildcard import {b.module!r} at L{b.line}."
                    origin_ln = b.line
                    break
                if not norm_alias or norm_alias in body_idents:
                    reason = NormalizationFallbackReason.IMPORT_BINDING_CHANGED
                    why = ("ambiguous package alias"
                           if not norm_alias else "still referenced in body")
                    detail = (f"Removed import {b.local_alias!r} "
                              f"from {b.module!r} ({why}).")
                    origin_ln = b.line
                    break
                if is_kotlin and _is_kotlin_convention_name(norm_alias):
                    reason = NormalizationFallbackReason.IMPORT_BINDING_CHANGED
                    detail = (f"Removed Kotlin operator/delegate import "
                              f"{norm_alias!r} from {b.module!r}.")
                    origin_ln = b.line
                    break
                if profile.import_family == "go":
                    reason = NormalizationFallbackReason.IMPORT_BINDING_CHANGED
                    detail = (f"Removed Go import {b.module!r} (package init "
                              "and compile contract cannot be verified "
                              "without disk lookup).")
                    origin_ln = b.line
                    break

        if reason is None and (_duplicate_local_aliases(pre_ex.bindings,
                                                        is_kotlin=is_kotlin)
                               != _duplicate_local_aliases(
                                   post_ex.bindings, is_kotlin=is_kotlin)):
            reason = NormalizationFallbackReason.IMPORT_BINDING_CHANGED
            detail = "Conflicting duplicate local import alias changed."

        summary = ImportDeltaSummary(
            pre_modules=pre_mods,
            post_modules=post_mods,
            added_modules=post_mods - pre_mods,
            removed_modules=pre_mods - post_mods,
            added_side_effect_imports=added_se,
            removed_side_effect_imports=removed_se,
            added_bindings=tuple(b.binding_triple() for b in added_b),
            removed_bindings=tuple(b.binding_triple() for b in removed_b),
            is_invariant=(reason is None),
            detail=detail,
        )
        return ImportInvarianceOutcome(
            summary=summary,
            pre_body_tokens=pre_ex.body_tokens,
            post_body_tokens=post_ex.body_tokens,
            pre_import_spans=pre_ex.import_line_spans,
            post_import_spans=post_ex.import_line_spans,
            failure_reason=reason,
            failure_detail=detail,
            origin_line=origin_ln,
            candidate_line=cand_ln,
        )


__all__ = (
    "ImportBindingInvarianceChecker",
    "ImportInvarianceOutcome",
)
