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
"""Pure zero-I/O commit-dialect value types, patterns, and helper functions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
import re
from types import MappingProxyType
from typing import Any, Final, Literal

__PURE_ZERO_IO__: Final[bool] = True

SubjectFormat = Literal["semantic", "bracket", "freeform"]
IssueSeverity = Literal["error", "warning"]
_VALID_SUBJECT_FORMATS: Final[frozenset[str]] = frozenset(
    {"semantic", "bracket", "freeform"})


class CommitDialect(str, Enum):
    """Canonical Git/Gerrit commit-message dialect identifiers."""

    AEMU_SEMANTIC = "aemu_semantic"
    STUDIO_BRACKET = "studio_bracket"
    ANDROID_PLATFORM = "android_platform"
    GENERIC = "generic"


DEFAULT_COMMIT_DIALECT: Final[CommitDialect] = CommitDialect.AEMU_SEMANTIC

ALLOWED_SEMANTIC_TYPES: Final[tuple[str, ...]] = ("feat", "fix", "build",
                                                  "docs", "chore", "test",
                                                  "refactor", "perf", "style")


def build_semantic_subject_pattern(
    allowed_types: Sequence[str] = ALLOWED_SEMANTIC_TYPES,) -> re.Pattern[str]:
    """Builds `<type>[(<scope>)]: <desc>` regex from `allowed_types`."""
    cleaned = tuple(t.strip() for t in allowed_types if t.strip())
    alts = "|".join(re.escape(t) for t in (cleaned or ALLOWED_SEMANTIC_TYPES))
    return re.compile(rf"^({alts})(?:\(([^)]*)\))?:[ \t]+(.+)$")


SEMANTIC_SUBJECT_PATTERN: Final[re.Pattern[str]] = (
    build_semantic_subject_pattern())
BRACKET_SUBJECT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(\[[^\[\]\r\n]*\](?:[ \t]*\[[^\[\]\r\n]*\])*)[ \t]+([^\[\r\n].*)$")
BRACKET_TAG_PATTERN: Final[re.Pattern[str]] = re.compile(r"\[([^\[\]\r\n]*)\]")

CHANGE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?m)^[ \t]*(?i:Change-Id):[ \t]*(I[0-9a-fA-F]{40})[ \t]*\r?$")
CHANGE_ID_LINE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?im)^[ \t]*Change-Id[ \t]*:")
BUG_LINE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?im)^[ \t]*Bug:[ \t]*"
    r"(?:(?:b/)?\d+(?:[ \t]*,[ \t]*(?:b/)?\d+)*|N/A|None)[ \t]*\r?$")
TEST_LINE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?im)^[ \t]*Test:[ \t]*(\S[^\r\n]*?)[ \t]*\r?$")
ORIGINAL_AUTHOR_LINE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*ORIGINAL_AUTHOR[ \t]*=(.*)$", re.IGNORECASE)

UNIVERSAL_FORBIDDEN_EQ_TRAILERS: Final[frozenset[str]] = frozenset(
    {"AGY", "CONV", "CONVERSATION", "TAG"})

_BANNED_CODENAME_HEX_TOKENS: Final[tuple[str,
                                         ...]] = ("6a696e6a75", "686165616e",
                                                  "68617272696574",
                                                  "6d6172746861")

IMPERATIVE_EXCEPTIONS: Final[frozenset[str]] = frozenset({
    "alias", "bias", "bleed", "breed", "bring", "embed", "exceed", "feed",
    "need", "ping", "proceed", "seed", "shed", "speed", "string", "succeed"
})

_AEMU_PATTERNS: Final[tuple[str, ...]] = ("hardware/google/aemu",
                                          "hardware/generic/goldfish",
                                          "external/qemu", "external/qemu-*",
                                          "external/goldfish*",
                                          "tools/vendor/google/emu*",
                                          "tools/emulator", "tools/netsim",
                                          "tools/rootcanal", "tools/buildsrc")

_GENERIC_PATTERNS: Final[tuple[str, ...]] = ("hardware/google/gfxstream",)

_STUDIO_PATTERNS: Final[tuple[str,
                              ...]] = ("tools/base", "tools/adt/idea",
                                       "tools/vendor/google",
                                       "tools/vendor/intellij", "tools/idea",
                                       "tools/studio", "tools/swt",
                                       "tools/analytics-library",
                                       "tools/data-binding")

_PLATFORM_PATTERNS: Final[tuple[str,
                                ...]] = ("qball", "extended-reality",
                                         "frameworks", "packages", "system",
                                         "hardware/interfaces", "device/google",
                                         "device/generic", "vendor/google/xr*",
                                         "vendor/xr", "android/xr")


def build_codename_pattern(extra_terms: Sequence[str] = ()) -> re.Pattern[str]:
    """Compiles a word-bounded regex covering go/xr-banned-word tokens."""
    tokens = [
        bytes.fromhex(hx).decode("ascii") for hx in _BANNED_CODENAME_HEX_TOKENS
    ]
    tokens.extend(t.strip() for t in extra_terms if t.strip())
    alts = "|".join(re.escape(tok) for tok in tokens)
    return re.compile(rf"(?<![A-Za-z])(?:{alts})(?![A-Za-z])", re.IGNORECASE)


DEFAULT_BANNED_CODENAME_RE: Final[re.Pattern[str]] = build_codename_pattern()


@dataclass(frozen=True)
class DialectSpec:
    """Deep-frozen, hashable policy specification for one commit dialect."""

    dialect: CommitDialect
    display_name: str
    subject_format: SubjectFormat
    preferred_subject_len: int
    max_subject_len: int
    max_line_len: int
    allowed_types: tuple[str, ...] = ()
    require_body: bool = True
    require_capitalized_description: bool = True
    forbid_trailing_period: bool = True
    require_bug_footer: bool = True
    require_test_footer: bool = True
    forbidden_trailers: frozenset[str] = UNIVERSAL_FORBIDDEN_EQ_TRAILERS
    forbidden_colon_trailers: frozenset[str] = frozenset()
    check_banned_codenames: bool = False
    require_change_id_for_commits: bool = True
    project_patterns: tuple[str, ...] = ()
    rel_path_prefixes: tuple[str, ...] = ()
    remediation_hint: str = ""
    metadata: Mapping[str,
                      str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if self.subject_format not in _VALID_SUBJECT_FORMATS:
            raise ValueError(
                f"Invalid subject_format {self.subject_format!r}; expected one "
                f"of {sorted(_VALID_SUBJECT_FORMATS)}.")
        if self.preferred_subject_len <= 0:
            raise ValueError(f"preferred_subject_len must be positive; got "
                             f"{self.preferred_subject_len}.")
        if self.max_subject_len < self.preferred_subject_len:
            raise ValueError(
                f"max_subject_len ({self.max_subject_len}) must be >= "
                f"preferred_subject_len ({self.preferred_subject_len}).")
        if self.max_line_len <= 0:
            raise ValueError(
                f"max_line_len must be positive; got {self.max_line_len}.")
        object.__setattr__(
            self, "allowed_types",
            tuple(t.strip() for t in self.allowed_types if t.strip()))
        object.__setattr__(
            self, "forbidden_trailers",
            frozenset(t.strip().upper() for t in self.forbidden_trailers))
        object.__setattr__(
            self, "forbidden_colon_trailers",
            frozenset(t.strip().lower() for t in self.forbidden_colon_trailers))
        object.__setattr__(
            self, "project_patterns",
            tuple(p.strip().strip("/") for p in self.project_patterns))
        object.__setattr__(
            self, "rel_path_prefixes",
            tuple(p.strip().strip("/") for p in self.rel_path_prefixes))
        meta = {str(k): str(v) for k, v in self.metadata.items()}
        object.__setattr__(self, "metadata", MappingProxyType(meta))

    def __hash__(self) -> int:
        return hash(
            (self.dialect, self.display_name, self.subject_format,
             self.preferred_subject_len, self.max_subject_len,
             self.max_line_len, self.allowed_types, self.require_body,
             self.require_capitalized_description, self.forbid_trailing_period,
             self.require_bug_footer, self.require_test_footer,
             self.forbidden_trailers, self.forbidden_colon_trailers,
             self.check_banned_codenames, self.require_change_id_for_commits,
             self.project_patterns, self.rel_path_prefixes,
             self.remediation_hint, tuple(sorted(self.metadata.items()))))


def _build_dialect_specs() -> Mapping[CommitDialect, DialectSpec]:
    return MappingProxyType({
        CommitDialect.AEMU_SEMANTIC:
            DialectSpec(
                dialect=CommitDialect.AEMU_SEMANTIC,
                display_name="Emulator Semantic",
                subject_format="semantic",
                preferred_subject_len=50,
                max_subject_len=72,
                max_line_len=72,
                allowed_types=ALLOWED_SEMANTIC_TYPES,
                project_patterns=_AEMU_PATTERNS,
                rel_path_prefixes=_AEMU_PATTERNS,
                remediation_hint=(
                    "Reword with `git commit --amend` using '<type>(<scope>): "
                    "<Description>' (<=50 chars preferred, <=72 max), body "
                    "<=72 chars, and Bug:/Test:/Change-Id: footers."),
                metadata={"commit_tool": "git"}),
        CommitDialect.STUDIO_BRACKET:
            DialectSpec(
                dialect=CommitDialect.STUDIO_BRACKET,
                display_name="Android Studio Bracket",
                subject_format="bracket",
                preferred_subject_len=72,
                max_subject_len=72,
                max_line_len=72,
                forbidden_colon_trailers=frozenset({"flag"}),
                project_patterns=_STUDIO_PATTERNS,
                rel_path_prefixes=_STUDIO_PATTERNS,
                remediation_hint=
                ("Reword with `git commit --amend` using '[Feature] Summary' "
                 "(<=72 chars), body <=72 chars, Bug:/Test:/Change-Id: footers, "
                 "and zero Flag: trailers."),
                metadata={"commit_tool": "git"}),
        CommitDialect.ANDROID_PLATFORM:
            DialectSpec(
                dialect=CommitDialect.ANDROID_PLATFORM,
                display_name="Android Platform",
                subject_format="bracket",
                preferred_subject_len=50,
                max_subject_len=72,
                max_line_len=72,
                check_banned_codenames=True,
                project_patterns=_PLATFORM_PATTERNS,
                rel_path_prefixes=_PLATFORM_PATTERNS,
                remediation_hint=(
                    "Reword with '[Subsystem] Short summary' (<=50 chars "
                    "preferred, <=72 max), body <=72 chars, Bug:/Test: footers, "
                    "and no confidential codenames (go/xr-banned-word)."),
                metadata={
                    "commit_tool": "git",
                    "banned_word_doc": "go/xr-banned-word"
                }),
        CommitDialect.GENERIC:
            DialectSpec(
                dialect=CommitDialect.GENERIC,
                display_name="Generic Gerrit",
                subject_format="freeform",
                preferred_subject_len=50,
                max_subject_len=72,
                max_line_len=72,
                require_body=False,
                require_capitalized_description=False,
                require_bug_footer=False,
                require_test_footer=False,
                project_patterns=_GENERIC_PATTERNS,
                rel_path_prefixes=_GENERIC_PATTERNS,
                remediation_hint=
                ("Keep the subject <=72 chars without a trailing period, wrap "
                 "body lines at 72 chars, and drop forbidden agent trailers."),
                metadata={"commit_tool": "git"})
    })


DIALECT_SPECS: Final[Mapping[CommitDialect,
                             DialectSpec]] = (_build_dialect_specs())


@dataclass(frozen=True)
class CommitMessageParts:
    """Parsed subject, body, and footer tuples with 1-based line numbers."""

    subject: str
    subject_line: int
    body_lines: tuple[tuple[int, str], ...]
    footer_lines: tuple[tuple[int, str], ...]
    raw_lines: tuple[str, ...]


@dataclass(frozen=True)
class CommitIssue:
    """Single structured commit-message finding with remediation guidance."""

    code: str
    severity: IssueSeverity
    message: str
    remediation: str
    line: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "line": self.line,
            "message": self.message,
            "remediation": self.remediation
        }


@dataclass(frozen=True)
class CommitValidationResult:
    """Structured outcome of validating a commit message against a dialect."""

    dialect: CommitDialect
    spec: DialectSpec
    subject: str
    subject_length: int
    max_body_line_length: int
    issues: tuple[CommitIssue, ...]

    @property
    def errors(self) -> tuple[CommitIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "error")

    @property
    def warnings(self) -> tuple[CommitIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "warning")

    @property
    def valid(self) -> bool:
        return not any(i.severity == "error" for i in self.issues)

    @property
    def error_messages(self) -> tuple[str, ...]:
        return tuple(i.message for i in self.issues if i.severity == "error")

    @property
    def warning_messages(self) -> tuple[str, ...]:
        return tuple(i.message for i in self.issues if i.severity == "warning")

    def to_dict(self) -> dict[str, Any]:
        return {
            "dialect": self.dialect.value,
            "valid": self.valid,
            "subject": self.subject,
            "subject_length": self.subject_length,
            "max_body_line_length": self.max_body_line_length,
            "errors": [i.message for i in self.errors],
            "warnings": [i.message for i in self.warnings],
            "issues": [i.to_dict() for i in self.issues]
        }


def get_dialect_spec(dialect: CommitDialect | str) -> DialectSpec:
    """Returns the frozen `DialectSpec` for a `CommitDialect` enum or name."""
    if isinstance(dialect, CommitDialect):
        return DIALECT_SPECS[dialect]
    key = dialect.strip().lower().replace("-", "_")
    for member in CommitDialect:
        if key in (member.value, member.name.lower()):
            return DIALECT_SPECS[member]
    valid = ", ".join(m.value for m in CommitDialect)
    raise ValueError(
        f"Unknown commit dialect {dialect!r}; expected one of: {valid}.")


def coerce_commit_dialect(
    dialect: CommitDialect | DialectSpec | str | None,) -> DialectSpec:
    """Normalizes a dialect argument to its frozen `DialectSpec`."""
    if dialect is None:
        return DIALECT_SPECS[DEFAULT_COMMIT_DIALECT]
    if isinstance(dialect, DialectSpec):
        return dialect
    if isinstance(dialect, (CommitDialect, str)):
        return get_dialect_spec(dialect)
    raise TypeError(f"Expected CommitDialect, DialectSpec, str, or None; got "
                    f"{type(dialect).__name__}.")


def semantic_pattern_for_spec(spec: DialectSpec) -> re.Pattern[str]:
    """Returns the semantic subject regex matching `spec.allowed_types`."""
    if not spec.allowed_types or spec.allowed_types == ALLOWED_SEMANTIC_TYPES:
        return SEMANTIC_SUBJECT_PATTERN
    return build_semantic_subject_pattern(spec.allowed_types)


def extract_all_change_ids(message: str) -> list[str]:
    """Extracts all valid Gerrit `Change-Id` tokens in `message`."""
    if not message:
        return []
    normalized = message.replace("\r\n", "\n").replace("\r", "\n")
    return CHANGE_ID_PATTERN.findall(normalized)


def extract_change_id(message: str) -> str | None:
    """Returns the first valid `Change-Id` token in `message`, if any."""
    found = extract_all_change_ids(message)
    return found[0] if found else None


def contains_banned_codename(
    text: str, extra_terms: Sequence[str] = ()) -> bool:
    """Returns True if `text` references a restricted hardware codename."""
    if not text:
        return False
    pat = (build_codename_pattern(extra_terms)
           if extra_terms else DEFAULT_BANNED_CODENAME_RE)
    return bool(pat.search(text))


def find_banned_codename_lines(
    message: str, extra_terms: Sequence[str] = ()) -> tuple[int, ...]:
    """Returns 1-based line numbers matching a restricted codename."""
    pat = (build_codename_pattern(extra_terms)
           if extra_terms else DEFAULT_BANNED_CODENAME_RE)
    normalized = message.replace("\r\n", "\n").replace("\r", "\n")
    return tuple(idx + 1
                 for idx, ln in enumerate(normalized.split("\n"))
                 if pat.search(ln))


def strip_subject_prefix(
        subject: str,
        dialect: CommitDialect | DialectSpec | str | None = None) -> str:
    """Extracts the description portion of a commit subject after its tag."""
    trimmed = subject.strip()
    if not trimmed:
        return ""
    brk = BRACKET_SUBJECT_PATTERN.match(trimmed)
    if dialect is None:
        sem = SEMANTIC_SUBJECT_PATTERN.match(trimmed)
        if sem:
            return sem.group(3).strip()
        return brk.group(2).strip() if brk else ""
    spec = coerce_commit_dialect(dialect)
    sem = semantic_pattern_for_spec(spec).match(trimmed)
    if spec.subject_format == "semantic":
        return sem.group(3).strip() if sem else ""
    if spec.subject_format == "bracket":
        return brk.group(2).strip() if brk else ""
    if sem:
        return sem.group(3).strip()
    return brk.group(2).strip() if brk else trimmed


def non_imperative_lead_word(
        subject: str,
        dialect: CommitDialect | DialectSpec | str | None = None) -> str:
    """Returns the lead description word if it looks non-imperative."""
    words = strip_subject_prefix(subject, dialect=dialect).split()
    if not words:
        return ""
    word = words[0].strip(",.:;")
    low = word.lower()
    if not low.isalpha() or low in IMPERATIVE_EXCEPTIONS:
        return ""
    if low.endswith(("ed", "ing")):
        return word
    if low.endswith("s") and not low.endswith(("ss", "us", "is")):
        return word
    return ""


__all__ = [
    "ALLOWED_SEMANTIC_TYPES", "BRACKET_SUBJECT_PATTERN", "BRACKET_TAG_PATTERN",
    "BUG_LINE_PATTERN", "CHANGE_ID_LINE_PATTERN", "CHANGE_ID_PATTERN",
    "CommitDialect", "CommitIssue", "CommitMessageParts",
    "CommitValidationResult", "DEFAULT_BANNED_CODENAME_RE",
    "DEFAULT_COMMIT_DIALECT", "DIALECT_SPECS", "DialectSpec",
    "IMPERATIVE_EXCEPTIONS", "IssueSeverity", "ORIGINAL_AUTHOR_LINE_PATTERN",
    "SEMANTIC_SUBJECT_PATTERN", "SubjectFormat", "TEST_LINE_PATTERN",
    "UNIVERSAL_FORBIDDEN_EQ_TRAILERS", "__PURE_ZERO_IO__", "build_codename_pattern",
    "build_semantic_subject_pattern", "coerce_commit_dialect",
    "contains_banned_codename", "extract_all_change_ids", "extract_change_id",
    "find_banned_codename_lines", "get_dialect_spec",
    "non_imperative_lead_word", "semantic_pattern_for_spec",
    "strip_subject_prefix"
]
