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
"""Pure zero-I/O shared immutable dataclasses for Layer-3 token normalizers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final, Protocol, runtime_checkable

from core.errors import FormalGateError
from lib.formal.normalizer_freeze import (
    EMPTY_STR_MAP,
    freeze_aligned_pairs,
    freeze_binding_triples,
    freeze_str_mapping,
    freeze_str_set,
    freeze_str_tuple,
    require_non_bool_int,
    resolve_delta_set,
)

__PURE_ZERO_IO__: Final[bool] = True

# Upper byte ceiling for full-file tokenization/AST normalization (1 MiB).
MAX_FULL_TOKENIZE_BYTES: Final[int] = 1_048_576


class NormalizationFallbackReason(str, Enum):
    """Structured fail-closed reasons for disabling diff fast-skip."""

    SYNTAX_ERROR = "syntax_error"
    RECURSION_ERROR = "recursion_error"
    ENCODING_OR_NUL_ERROR = "encoding_or_nul_error"
    INPUT_TOO_LARGE = "input_too_large"
    INDENTATION_MISMATCH = "indentation_mismatch"
    TAB_INDENTATION = "tab_indentation"
    BLOCK_SCALAR_UNSAFE = "block_scalar_unsafe"
    FLOW_COLLECTION_DELTA = "flow_collection_delta"
    YAML_ANCHOR_OR_ALIAS_DELTA = "yaml_anchor_or_alias_delta"
    YAML_DOCUMENT_MARKER_DELTA = "yaml_document_marker_delta"
    UNCLOSED_QUOTE_OR_STRING = "unclosed_quote_or_string"
    UNCLOSED_COMMENT = "unclosed_comment"
    NESTING_VIOLATION = "nesting_violation"
    IMPORT_EXPANSION = "import_expansion"
    IMPORT_BINDING_CHANGED = "import_binding_changed"
    SIDE_EFFECT_IMPORT_DELTA = "side_effect_import_delta"
    PREPROCESSOR_OR_INCLUDE_DELTA = "preprocessor_or_include_delta"
    OPAQUE_CONSTRUCT_DELTA = "opaque_construct_delta"
    REGEX_SENSITIVE_LINE_CHANGED = "regex_sensitive_line_changed"
    ASI_BOUNDARY_CHANGED = "asi_boundary_changed"
    AST_STRUCTURE_CHANGED = "ast_structure_changed"
    TOKEN_SEQUENCE_CHANGED = "token_sequence_changed"
    UNSUPPORTED_LANGUAGE = "unsupported_language"
    INVALID_INPUT = "invalid_input"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class AlignedLinePair:
    """Immutable 1-based `(origin_line, candidate_line)` mapping entry."""

    origin_line: int
    candidate_line: int

    def __post_init__(self) -> None:
        o_ln = require_non_bool_int(self.origin_line,
                                    label="origin_line",
                                    minimum=1)
        c_ln = require_non_bool_int(self.candidate_line,
                                    label="candidate_line",
                                    minimum=1)
        object.__setattr__(self, "origin_line", o_ln)
        object.__setattr__(self, "candidate_line", c_ln)

    def as_tuple(self) -> tuple[int, int]:
        """Returns the raw 2-tuple consumed by span-remapping helpers."""
        return (self.origin_line, self.candidate_line)


@dataclass(frozen=True)
class NormalizationFallbackRecord:
    """Deep-frozen diagnostic record attached when fast-skip is declined."""

    reason: NormalizationFallbackReason
    detail: str
    remediation: str
    origin_line: int | None = None
    candidate_line: int | None = None
    context: Mapping[str, str] = EMPTY_STR_MAP

    def __post_init__(self) -> None:
        if not isinstance(self.reason, NormalizationFallbackReason):
            raise TypeError(f"Invalid reason={self.reason!r}: expected "
                            "NormalizationFallbackReason enum member.")
        if not isinstance(self.detail, str) or not self.detail.strip():
            raise ValueError(
                "NormalizationFallbackRecord.detail must be a non-empty "
                "string describing why normalization declined fast-skip.")
        if not isinstance(self.remediation,
                          str) or not self.remediation.strip():
            raise ValueError(
                "NormalizationFallbackRecord.remediation must be a non-empty "
                "actionable string per go/error-messages.")
        if self.origin_line is not None:
            o_ln = require_non_bool_int(self.origin_line,
                                        label="origin_line",
                                        minimum=1)
            object.__setattr__(self, "origin_line", o_ln)
        if self.candidate_line is not None:
            c_ln = require_non_bool_int(self.candidate_line,
                                        label="candidate_line",
                                        minimum=1)
            object.__setattr__(self, "candidate_line", c_ln)
        object.__setattr__(self, "context", freeze_str_mapping(self.context))

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable snapshot of this fallback record."""
        payload: dict[str, Any] = {
            "reason": self.reason.value,
            "detail": self.detail,
            "remediation": self.remediation,
        }
        if self.origin_line is not None:
            payload["origin_line"] = self.origin_line
        if self.candidate_line is not None:
            payload["candidate_line"] = self.candidate_line
        if self.context:
            payload["context"] = dict(self.context)
        return payload


@dataclass(frozen=True)
class ImportBinding:
    """Deep-frozen canonical representation of one static import binding."""

    module: str
    symbol: str
    local_alias: str
    is_side_effect: bool = False
    is_wildcard: bool = False
    is_type_only: bool = False
    relative_level: int = 0
    line: int = 1
    is_explicit_alias: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "module", str(self.module))
        object.__setattr__(self, "symbol", str(self.symbol))
        object.__setattr__(self, "local_alias", str(self.local_alias))
        object.__setattr__(self, "is_side_effect", bool(self.is_side_effect))
        object.__setattr__(self, "is_wildcard", bool(self.is_wildcard))
        object.__setattr__(self, "is_type_only", bool(self.is_type_only))
        object.__setattr__(self, "is_explicit_alias",
                           bool(self.is_explicit_alias))
        lvl = require_non_bool_int(self.relative_level,
                                   label="relative_level",
                                   minimum=0)
        ln = require_non_bool_int(self.line, label="line", minimum=1)
        object.__setattr__(self, "relative_level", lvl)
        object.__setattr__(self, "line", ln)

    def binding_triple(self) -> tuple[str, str, str]:
        """Returns the normalized `(module, symbol, local_alias)` tuple."""
        return (self.module, self.symbol, self.local_alias)

    def semantic_key(
        self,) -> tuple[int, str, str, str, bool, bool, bool, bool]:
        """Returns the full key distinguishing relative, alias, and flags."""
        return (self.relative_level, self.module, self.symbol, self.local_alias,
                self.is_side_effect, self.is_wildcard, self.is_type_only,
                self.is_explicit_alias)


@dataclass(frozen=True)
class ImportDeltaSummary:
    """Deep-frozen summary of module and binding changes across two blobs."""

    pre_modules: frozenset[str] = frozenset()
    post_modules: frozenset[str] = frozenset()
    added_modules: frozenset[str] | None = None
    removed_modules: frozenset[str] | None = None
    added_side_effect_imports: frozenset[str] = frozenset()
    removed_side_effect_imports: frozenset[str] = frozenset()
    added_bindings: tuple[tuple[str, str, str], ...] = ()
    removed_bindings: tuple[tuple[str, str, str], ...] = ()
    is_invariant: bool = True
    detail: str = ""

    def __post_init__(self) -> None:
        pre = freeze_str_set(self.pre_modules, label="pre_modules")
        post = freeze_str_set(self.post_modules, label="post_modules")
        add_m = resolve_delta_set(self.added_modules,
                                  post - pre,
                                  label="added_modules")
        rem_m = resolve_delta_set(self.removed_modules,
                                  pre - post,
                                  label="removed_modules")
        add_se = freeze_str_set(self.added_side_effect_imports,
                                label="added_side_effect_imports")
        rem_se = freeze_str_set(self.removed_side_effect_imports,
                                label="removed_side_effect_imports")
        add_b = freeze_binding_triples(self.added_bindings,
                                       label="added_bindings")
        rem_b = freeze_binding_triples(self.removed_bindings,
                                       label="removed_bindings")
        object.__setattr__(self, "pre_modules", pre)
        object.__setattr__(self, "post_modules", post)
        object.__setattr__(self, "added_modules", add_m)
        object.__setattr__(self, "removed_modules", rem_m)
        object.__setattr__(self, "added_side_effect_imports", add_se)
        object.__setattr__(self, "removed_side_effect_imports", rem_se)
        object.__setattr__(self, "added_bindings", add_b)
        object.__setattr__(self, "removed_bindings", rem_b)
        object.__setattr__(self, "is_invariant", bool(self.is_invariant))
        object.__setattr__(self, "detail", str(self.detail))

    @property
    def is_non_expanding(self) -> bool:
        """Returns True iff `post_modules <= pre_modules`."""
        return self.post_modules.issubset(self.pre_modules)

    def to_dict(self) -> dict[str, Any]:
        """Returns a deterministic JSON-serializable summary mapping."""
        return {
            "pre_modules":
                sorted(self.pre_modules),
            "post_modules":
                sorted(self.post_modules),
            "added_modules":
                sorted(self.added_modules or frozenset()),
            "removed_modules":
                sorted(self.removed_modules or frozenset()),
            "added_side_effect_imports":
                sorted(self.added_side_effect_imports),
            "removed_side_effect_imports":
                sorted(self.removed_side_effect_imports),
            "added_bindings": [list(b) for b in self.added_bindings],
            "removed_bindings": [list(b) for b in self.removed_bindings],
            "is_non_expanding":
                self.is_non_expanding,
            "is_invariant":
                self.is_invariant,
            "detail":
                self.detail,
        }


@dataclass(frozen=True)
class NormalizedTokenResult:
    """Deep-frozen outcome returned by every Layer-3 token normalizer."""

    language: str
    fast_skip_allowed: bool
    fallback_reason: NormalizationFallbackReason | None = None
    fallback_record: NormalizationFallbackRecord | None = None
    aligned_token_line_pairs: tuple[tuple[int, int], ...] = ()
    import_delta_summary: ImportDeltaSummary | None = None
    pre_token_count: int = 0
    post_token_count: int = 0
    diagnostics: Mapping[str,
                         str] = field(default_factory=lambda: EMPTY_STR_MAP)

    def __post_init__(self) -> None:
        if not isinstance(self.language, str) or not self.language.strip():
            raise ValueError("language must be a non-empty string.")
        if not isinstance(self.fast_skip_allowed, bool):
            raise TypeError("fast_skip_allowed must be bool.")
        if self.fallback_reason is not None and not isinstance(
                self.fallback_reason, NormalizationFallbackReason):
            raise TypeError(
                "fallback_reason must be NormalizationFallbackReason | None.")
        if self.fallback_record is not None and not isinstance(
                self.fallback_record, NormalizationFallbackRecord):
            raise TypeError(
                "fallback_record must be NormalizationFallbackRecord | None.")
        if self.import_delta_summary is not None and not isinstance(
                self.import_delta_summary, ImportDeltaSummary):
            raise TypeError(
                "import_delta_summary must be ImportDeltaSummary | None.")
        if self.fast_skip_allowed and self.fallback_reason is not None:
            raise FormalGateError(
                "fast_skip_allowed=True cannot carry fallback_reason="
                f"{self.fallback_reason!r}.",
                error_code="INVALID_NORMALIZER_RESULT",
                remediation="Clear fallback_reason when fast_skip_allowed=True.",
            )
        if self.fast_skip_allowed and self.fallback_record is not None:
            raise FormalGateError(
                "fast_skip_allowed=True cannot carry a fallback_record.",
                error_code="INVALID_NORMALIZER_RESULT",
                remediation="Clear fallback_record when fast_skip_allowed=True.",
            )
        if not self.fast_skip_allowed and self.fallback_reason is None:
            raise FormalGateError(
                "fast_skip_allowed=False requires a fallback_reason.",
                error_code="INVALID_NORMALIZER_RESULT",
                remediation="Attach a NormalizationFallbackReason on fallback.",
            )
        if (self.fallback_record is not None and
                self.fallback_reason is not None and
                self.fallback_record.reason != self.fallback_reason):
            raise FormalGateError(
                f"Mismatched fallback_record.reason "
                f"{self.fallback_record.reason!r} vs {self.fallback_reason!r}.",
                error_code="INVALID_NORMALIZER_RESULT",
                remediation="Align fallback_reason and fallback_record.reason.",
            )
        object.__setattr__(self, "aligned_token_line_pairs",
                           freeze_aligned_pairs(self.aligned_token_line_pairs))
        object.__setattr__(
            self, "pre_token_count",
            require_non_bool_int(self.pre_token_count,
                                 label="pre_token_count",
                                 minimum=0))
        object.__setattr__(
            self, "post_token_count",
            require_non_bool_int(self.post_token_count,
                                 label="post_token_count",
                                 minimum=0))
        object.__setattr__(self, "diagnostics",
                           freeze_str_mapping(self.diagnostics))

    @property
    def aligned_pairs(self) -> tuple[AlignedLinePair, ...]:
        """Returns typed `AlignedLinePair` wrappers for each line pair."""
        return tuple(
            AlignedLinePair(o, c) for o, c in self.aligned_token_line_pairs)

    def to_dict(self) -> dict[str, Any]:
        """Serializes this result to a JSON-compatible dictionary."""
        return {
            "language": self.language,
            "fast_skip_allowed": self.fast_skip_allowed,
            "fallback_reason": (None if self.fallback_reason is None else
                                self.fallback_reason.value),
            "fallback_record": (None if self.fallback_record is None else
                                self.fallback_record.to_dict()),
            "aligned_token_line_pairs": [
                list(p) for p in self.aligned_token_line_pairs
            ],
            "import_delta_summary": (None if self.import_delta_summary is None
                                     else self.import_delta_summary.to_dict()),
            "pre_token_count": self.pre_token_count,
            "post_token_count": self.post_token_count,
            "diagnostics": dict(self.diagnostics),
        }


@runtime_checkable
class LanguageNormalizerProtocol(Protocol):
    """Protocol implemented by all Layer-3 per-language token normalizers."""

    def compare_blobs(
        self,
        pre_text: str,
        post_text: str,
        *,
        rel_path: str = "",
        max_bytes: int | None = None,
    ) -> NormalizedTokenResult:
        """Compares two source blobs and decides whether fast-skip is safe."""


__all__ = (
    "AlignedLinePair",
    "EMPTY_STR_MAP",
    "ImportBinding",
    "ImportDeltaSummary",
    "LanguageNormalizerProtocol",
    "MAX_FULL_TOKENIZE_BYTES",
    "NormalizationFallbackReason",
    "NormalizationFallbackRecord",
    "NormalizedTokenResult",
    "freeze_str_mapping",
    "freeze_str_set",
    "freeze_str_tuple",
    "require_non_bool_int",
)
