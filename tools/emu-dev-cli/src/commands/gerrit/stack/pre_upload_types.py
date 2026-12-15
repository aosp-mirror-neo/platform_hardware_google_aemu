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
"""Core value types and check interface for `gerrit stack pre-upload`."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any

from commands.harness.code_guardrails import CPP_EXTENSIONS
from lib.commit_dialects import DialectSpec
from lib.formal.anchors import FileDiffLineSpans, split_blob_lines

COMMIT_MSG_PATH = "/COMMIT_MSG"
MAX_SNIPPET_CHARS = 80

CHECK_COMMIT_MESSAGE = "commit-message"
CHECK_CC_BINARY_MANIFEST = "cc-binary-manifest"
CHECK_ERROR_MESSAGES = "error-messages"
CHECK_LIBRARY_REUSE = "library-reuse"
CHECK_FORMAL_SPEC_HYGIENE = "formal-spec-hygiene"


class Severity(str, Enum):
    """How a finding affects the upload: errors block it, warnings only advise."""

    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class Finding:
    """One problem found in a commit, with the fix a reviewer would ask for."""

    check: str
    severity: Severity
    message: str
    remediation: str
    path: str = ""
    line: int = 0

    @property
    def location(self) -> str:
        """`path:line`, `path`, or an empty string when the finding is commit-wide."""
        if self.path and self.line:
            return f"{self.path}:{self.line}"
        return self.path

    def to_dict(self) -> dict[str, Any]:
        """Serializes the finding into a JSON-compatible dictionary."""
        return {
            "check": self.check,
            "severity": self.severity.value,
            "path": self.path,
            "line": self.line,
            "message": self.message,
            "remediation": self.remediation,
        }


@dataclass(frozen=True)
class ChangedFile:
    """A file touched by the audited change: its added lines and its new content."""

    path: str
    added_lines: Mapping[int, str]
    content: str = ""
    removed_lines: Mapping[int, str] = field(default_factory=dict)
    is_deleted: bool = False

    @property
    def suffix(self) -> str:
        return PurePosixPath(self.path).suffix.lower()

    @property
    def is_cpp(self) -> bool:
        return self.suffix in CPP_EXTENSIONS

    @property
    def is_python(self) -> bool:
        return self.suffix == ".py"

    @property
    def is_test(self) -> bool:
        """True for unit test sources, where terse error text is acceptable."""
        name = PurePosixPath(self.path).name.lower()
        parts = PurePosixPath(self.path).parts
        return ("_test." in name or "_unittest." in name
                or name.startswith("test_")
                or any(p in ("tests", "testing") for p in parts))

    def content_lines(self) -> list[str]:
        return list(split_blob_lines(self.content))


@dataclass(frozen=True)
class PreUploadTarget:
    """One unit the audit inspects: a commit, or the uncommitted working tree.

    Attributes:
        diff_text: Raw unified diff text for the target, used as fallback when
            `diff_spans` is `None`.
        diff_spans: Optional pre-parsed `FileDiffLineSpans` for working-tree
            targets; when non-`None`, formal hygiene consumes these directly so
            `diff_text` is not re-parsed.
    """

    label: str
    commit: str
    commit_message: str | None
    files: tuple[ChangedFile, ...]
    is_goldfish: bool
    repo_root: Path | None = None
    dialect_spec: DialectSpec | None = None
    diff_text: str = ""
    diff_spans: tuple[FileDiffLineSpans, ...] | None = None

    @property
    def subject(self) -> str:
        message = (self.commit_message or "").strip()
        lines = split_blob_lines(message)
        return lines[0] if lines else ""


class PreUploadCheck(ABC):
    """Strategy interface for one pre-upload review check."""

    name: str = ""
    title: str = ""

    def skip_reason(self, target: PreUploadTarget) -> str:
        """Returns why the check cannot run on `target`, or an empty string."""
        del target
        return ""

    @abstractmethod
    def run(self, target: PreUploadTarget) -> list[Finding]:
        """Returns the findings for `target`."""


@dataclass(frozen=True)
class TargetResult:
    """Findings for one audited commit (or the working tree)."""

    label: str
    commit: str
    subject: str
    findings: tuple[Finding, ...]
    skipped: tuple[str, ...]

    def count(self, severity: Severity) -> int:
        return sum(1 for f in self.findings if f.severity == severity)

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "commit": self.commit,
            "subject": self.subject,
            "errors": self.count(Severity.ERROR),
            "warnings": self.count(Severity.WARNING),
            "skipped": list(self.skipped),
            "findings": [finding.to_dict() for finding in self.findings],
        }


@dataclass(frozen=True)
class PreUploadReport(Mapping[str, Any]):
    """Structured output of `gerrit stack pre-upload`."""

    repo: str
    mode: str
    base: str
    checks: tuple[str, ...]
    strict: bool
    targets: tuple[TargetResult, ...]

    @property
    def errors(self) -> int:
        return sum(t.count(Severity.ERROR) for t in self.targets)

    @property
    def warnings(self) -> int:
        return sum(t.count(Severity.WARNING) for t in self.targets)

    @property
    def passed(self) -> bool:
        """False when an error, or under `--strict` a warning, blocks the upload."""
        return self.errors == 0 and not (self.strict and self.warnings)

    @property
    def summary(self) -> str:
        count = len(self.targets)
        if not count:
            return (
                f"Nothing to audit: {self.base}..HEAD has no commits. "
                "Pass --commit <ref> or --working-tree to audit something else."
            )
        noun = "target" if count == 1 else "targets"
        verdict = "ready to upload" if self.passed else "fix before uploading"
        return (f"Pre-upload audit of {count} {noun}: {self.errors} error(s), "
                f"{self.warnings} warning(s); {verdict}.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "mode": self.mode,
            "base": self.base,
            "checks": list(self.checks),
            "strict": self.strict,
            "passed": self.passed,
            "errors": self.errors,
            "warnings": self.warnings,
            "targets": [target.to_dict() for target in self.targets],
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())


@dataclass(frozen=True)
class PreUploadArgs:
    """Validated arguments for `StackPreUploadCommand`."""

    repo: str = "."
    commit: str = ""
    base: str = ""
    working_tree: bool = False
    message_file: str = ""
    checks: tuple[str, ...] = ()
    strict: bool = False


def snippet_text(text: str) -> str:
    """Collapses whitespace and truncates `text` to `MAX_SNIPPET_CHARS`."""
    collapsed = " ".join(text.split())
    if len(collapsed) > MAX_SNIPPET_CHARS:
        return collapsed[:MAX_SNIPPET_CHARS - 3] + "..."
    return collapsed
