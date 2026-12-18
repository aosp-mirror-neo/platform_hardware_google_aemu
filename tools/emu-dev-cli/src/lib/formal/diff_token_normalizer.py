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
"""Pure zero-I/O registry facade for Layer-3 language token normalizers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.clike_lexical_normalizer import CLikeLexicalNormalizer
from lib.formal.clike_lexical_profiles import EXTENSION_TO_PROFILE
from lib.formal.normalizer_types import (
    AlignedLinePair,
    ImportDeltaSummary,
    LanguageNormalizerProtocol,
    MAX_FULL_TOKENIZE_BYTES,
    NormalizationFallbackReason,
    NormalizationFallbackRecord,
    NormalizedTokenResult,
)
from lib.formal.normalizer_validation import (
    extract_path_extension,
    make_fallback_result,
    validate_max_bytes,
)
from lib.formal.python_ast_normalizer import PythonAstNormalizer
from lib.formal.yaml_indentation_normalizer import YamlIndentationNormalizer

__PURE_ZERO_IO__: Final[bool] = True

PYTHON_EXTENSIONS: Final[frozenset[str]] = frozenset({".py", ".pyi"})
YAML_EXTENSIONS: Final[frozenset[str]] = frozenset({".yaml", ".yml"})


def _build_extension_map() -> Mapping[str, str]:
    mapping: dict[str, str] = {}
    for ext in sorted(PYTHON_EXTENSIONS):
        mapping[ext] = "python"
    for ext in sorted(YAML_EXTENSIONS):
        mapping[ext] = "yaml"
    for ext, profile in sorted(EXTENSION_TO_PROFILE.items()):
        mapping[ext] = profile.name
    return MappingProxyType(mapping)


SUPPORTED_EXTENSION_TO_LANGUAGE: Final[Mapping[str,
                                               str]] = (_build_extension_map())

SUPPORTED_EXTENSIONS: Final[frozenset[str]] = frozenset(
    SUPPORTED_EXTENSION_TO_LANGUAGE.keys())

SUPPORTED_LANGUAGES: Final[frozenset[str]] = frozenset(
    SUPPORTED_EXTENSION_TO_LANGUAGE.values())


def _validate_rel_path(rel_path: object) -> str | None:
    """Returns normalized path label or None when `rel_path` is invalid."""
    if not isinstance(rel_path, str):
        return None
    cleaned = rel_path.strip()
    if not cleaned or "\x00" in cleaned:
        return None
    return cleaned


def detect_normalizer_language(rel_path: str) -> str | None:
    """Returns canonical language name for `rel_path`, or None if unsupported."""
    cleaned = _validate_rel_path(rel_path)
    if cleaned is None:
        return None
    return SUPPORTED_EXTENSION_TO_LANGUAGE.get(extract_path_extension(cleaned))


def is_supported_normalizer_path(rel_path: str) -> bool:
    """Returns True when `rel_path` has a registered token normalizer."""
    return detect_normalizer_language(rel_path) is not None


@dataclass(frozen=True)
class LanguageTokenNormalizer:
    """Deep-frozen registry facade dispatching Python, YAML, and C-like files."""

    default_max_bytes: int = MAX_FULL_TOKENIZE_BYTES
    python_normalizer: LanguageNormalizerProtocol = field(
        default_factory=PythonAstNormalizer)
    yaml_normalizer: LanguageNormalizerProtocol = field(
        default_factory=YamlIndentationNormalizer)
    clike_normalizer: CLikeLexicalNormalizer = field(
        default_factory=CLikeLexicalNormalizer)
    extension_to_language: Mapping[str, str] = field(
        default_factory=lambda: SUPPORTED_EXTENSION_TO_LANGUAGE)

    def __post_init__(self) -> None:
        validate_max_bytes(self.default_max_bytes)
        if not isinstance(self.extension_to_language, Mapping):
            raise FormalGateError(
                "extension_to_language must be a mapping of '.ext' -> language.",
                error_code="INVALID_NORMALIZER_REGISTRY",
                remediation="Pass a dict or MappingProxyType mapping lowercased "
                "extensions to registered language names.",
            )
        frozen: dict[str, str] = {}
        for ext, lang in self.extension_to_language.items():
            norm_ext = str(ext).strip().lower()
            norm_lang = str(lang).strip().lower()
            if not norm_ext.startswith(".") or len(norm_ext) < 2:
                raise ValueError(
                    f"Invalid extension key {ext!r}: expected '.<suffix>' "
                    "(for example '.py').")
            if norm_lang not in SUPPORTED_LANGUAGES:
                allowed = ", ".join(sorted(SUPPORTED_LANGUAGES))
                raise ValueError(
                    f"Unknown language {lang!r} for extension {ext!r}; "
                    f"expected one of: {allowed}.")
            if norm_ext in frozen and frozen[norm_ext] != norm_lang:
                raise ValueError(
                    f"Conflicting duplicate extension key {ext!r} "
                    f"(normalized {norm_ext!r}): {frozen[norm_ext]!r} vs "
                    f"{norm_lang!r}.")
            frozen[norm_ext] = norm_lang
        object.__setattr__(self, "extension_to_language",
                           MappingProxyType(frozen))

    def supported_extensions(self) -> frozenset[str]:
        """Returns the immutable set of lowercased extensions handled here."""
        return frozenset(self.extension_to_language.keys())

    def language_for_path(self, rel_path: str) -> str | None:
        """Resolves the canonical registered language name for `rel_path`."""
        cleaned = _validate_rel_path(rel_path)
        if cleaned is None:
            return None
        return self.extension_to_language.get(extract_path_extension(cleaned))

    def compare_blobs(
        self,
        pre_text: str,
        post_text: str,
        *,
        rel_path: str = "",
        max_bytes: int | None = None,
    ) -> NormalizedTokenResult:
        """Dispatches `(pre_text, post_text)` normalization by `rel_path`.

        Matches `LanguageNormalizerProtocol.compare_blobs`.
        """
        limit = validate_max_bytes(self.default_max_bytes if max_bytes is
                                   None else max_bytes)
        cleaned = _validate_rel_path(rel_path)
        if cleaned is None:
            return make_fallback_result(
                language="unknown",
                reason=NormalizationFallbackReason.UNSUPPORTED_LANGUAGE,
                detail=(f"Cannot determine normalizer language for invalid or "
                        f"empty rel_path={rel_path!r}."),
                remediation="Pass a non-empty repository-relative file path "
                "with a supported extension and no NUL bytes.",
            )
        ext = extract_path_extension(cleaned)
        lang = self.extension_to_language.get(ext)
        if lang is None:
            ext_label = ext or "<none>"
            return make_fallback_result(
                language="unknown",
                reason=NormalizationFallbackReason.UNSUPPORTED_LANGUAGE,
                detail=(f"{cleaned}: extension {ext_label!r} has no registered "
                        "Layer-3 token normalizer; failing closed."),
                remediation="Skip fast-skip and run full review/verification "
                "for unsupported file extensions.",
                context={
                    "rel_path": cleaned,
                    "extension": ext_label,
                },
            )
        if lang == "python":
            return self.python_normalizer.compare_blobs(pre_text,
                                                        post_text,
                                                        rel_path=cleaned,
                                                        max_bytes=limit)
        if lang == "yaml":
            return self.yaml_normalizer.compare_blobs(pre_text,
                                                      post_text,
                                                      rel_path=cleaned,
                                                      max_bytes=limit)
        return self.clike_normalizer.compare_blobs(
            pre_text,
            post_text,
            rel_path=cleaned,
            language=lang,
            max_bytes=limit,
        )


DEFAULT_TOKEN_NORMALIZER: Final[LanguageTokenNormalizer] = (
    LanguageTokenNormalizer())


def compare_blobs_for_fast_skip(
    rel_path: str,
    pre_text: str,
    post_text: str,
    *,
    max_bytes: int | None = None,
    normalizer: LanguageTokenNormalizer | None = None,
) -> NormalizedTokenResult:
    """Canonical facade entrypoint returning fast-skip verdict and line pairs.

    Fails closed (`fast_skip_allowed=False`) with structured `fallback_reason`
    on any unsupported extension, oversize input (`> max_bytes`), parse/lex
    error, indentation shift, import/include expansion, side-effect import
    change, ASI boundary delta, or executable token mismatch.
    """
    active = (DEFAULT_TOKEN_NORMALIZER if normalizer is None else normalizer)
    if not isinstance(active, LanguageTokenNormalizer):
        raise TypeError(
            f"Expected LanguageTokenNormalizer, got {type(active).__name__}. "
            "Pass a LanguageTokenNormalizer instance or omit `normalizer`.")
    return active.compare_blobs(pre_text,
                                post_text,
                                rel_path=rel_path,
                                max_bytes=max_bytes)


__all__ = (
    "AlignedLinePair",
    "DEFAULT_TOKEN_NORMALIZER",
    "ImportDeltaSummary",
    "LanguageNormalizerProtocol",
    "LanguageTokenNormalizer",
    "MAX_FULL_TOKENIZE_BYTES",
    "NormalizationFallbackReason",
    "NormalizationFallbackRecord",
    "NormalizedTokenResult",
    "PYTHON_EXTENSIONS",
    "SUPPORTED_EXTENSIONS",
    "SUPPORTED_EXTENSION_TO_LANGUAGE",
    "SUPPORTED_LANGUAGES",
    "YAML_EXTENSIONS",
    "compare_blobs_for_fast_skip",
    "detect_normalizer_language",
    "is_supported_normalizer_path",
)
