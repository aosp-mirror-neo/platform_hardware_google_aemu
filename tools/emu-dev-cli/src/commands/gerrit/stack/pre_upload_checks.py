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

"""Review checks that `gerrit stack pre-upload` runs on a commit before it is uploaded.

Each check only looks at lines the change adds, so legacy code around a change never
fails the audit. Errors block the upload; warnings are heuristics a reviewer would raise
and only block with `--strict`.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
import re

from commands.gerrit.stack.error_message_check import ErrorMessageCheck
from commands.gerrit.stack.formal_spec_adapter import run_formal_spec_hygiene
from commands.gerrit.stack.pre_upload_types import (
    CHECK_CC_BINARY_MANIFEST,
    CHECK_COMMIT_MESSAGE,
    CHECK_FORMAL_SPEC_HYGIENE,
    CHECK_LIBRARY_REUSE,
    COMMIT_MSG_PATH,
    ChangedFile,
    Finding,
    PreUploadCheck,
    PreUploadTarget,
    Severity,
    snippet_text,
)
from commands.gerrit.stack.state_proof_adapter import (
    CHECK_STATE_PROOF_RECEIPT,
    StateProofReceiptCheck,
)
from commands.harness.code_guardrails import BAZEL_BUILD_FILENAMES
from commands.harness.constants import (
    LINKSHARED_TRUE_PATTERN,
    RAW_CC_BINARY_BLOCK_PATTERN,
    RAW_FSTREAM_PATTERN,
)
from core.git import GitService
from lib.commit_dialects import (
    audit_commit_message,
    resolve_commit_dialect,
)
from lib.formal.manifest import FormalHygieneProvider
from lib.goldfish_libs_catalog import REUSABLE_LIBS_CATALOG

CC_BINARY_MANIFEST_BUG = "b/572839247"


class CommitMessageCheck(PreUploadCheck):
    """Dialect-aware commit format, required footers, banned tags, and imperative mood."""

    name = CHECK_COMMIT_MESSAGE
    title = "Commit message"

    def skip_reason(self, target: PreUploadTarget) -> str:
        if target.commit_message is None:
            return "no commit message to check (pass --message-file to check a draft)"
        return ""

    def run(self, target: PreUploadTarget) -> list[Finding]:
        spec = target.dialect_spec or resolve_commit_dialect(target.repo_root).spec
        result = audit_commit_message(
            target.commit_message or "",
            dialect=spec,
            require_change_id=bool(target.commit) and spec.require_change_id_for_commits,
            check_imperative=True,
        )
        return [
            Finding(
                self.name,
                Severity.ERROR if issue.severity == "error" else Severity.WARNING,
                issue.message,
                issue.remediation,
                COMMIT_MSG_PATH,
                issue.line,
            )
            for issue in result.issues
        ]


def cc_binary_calls(content: str) -> list[tuple[str, int, int, bool]]:
    """Returns `(name, first_line, last_line, linkshared)` for each `cc_binary(...)` call.

    BUILD files are parsed as Python syntax so nested `glob()`/`select()` arguments are
    handled; files that do not parse fall back to the harness guardrail's regex.
    """
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return _cc_binary_calls_by_regex(content)
    calls: list[tuple[str, int, int, bool]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id != "cc_binary":
            continue
        keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        name_node = keywords.get("name")
        name = name_node.value if isinstance(name_node, ast.Constant) else "?"
        linkshared = keywords.get("linkshared")
        is_shared = isinstance(linkshared, ast.Constant) and linkshared.value in (True, 1)
        calls.append((str(name), node.lineno, node.end_lineno or node.lineno, is_shared))
    return calls


def _cc_binary_calls_by_regex(content: str) -> list[tuple[str, int, int, bool]]:
    calls: list[tuple[str, int, int, bool]] = []
    for match in RAW_CC_BINARY_BLOCK_PATTERN.finditer(content):
        first = content.count("\n", 0, match.start()) + 1
        name = re.search(r'\bname\s*=\s*"([^"]+)"', match.group(1))
        calls.append((
            name.group(1) if name else "?",
            first,
            first + match.group(0).count("\n"),
            bool(LINKSHARED_TRUE_PATTERN.search(match.group(1))),
        ))
    return calls


class CcBinaryManifestCheck(PreUploadCheck):
    """New or edited goldfish executables must embed the Windows UTF-8 manifest."""

    name = CHECK_CC_BINARY_MANIFEST
    title = "cc_binary_with_manifest"

    def skip_reason(self, target: PreUploadTarget) -> str:
        if not target.is_goldfish:
            return "only goldfish provides //emulator/tools:cc_binary_with_manifest.bzl"
        return ""

    def run(self, target: PreUploadTarget) -> list[Finding]:
        build_files = [
            f for f in target.files if PurePosixPath(f.path).name in BAZEL_BUILD_FILENAMES
        ]
        return [finding for changed in build_files for finding in self._file_findings(changed)]

    def _file_findings(self, changed: ChangedFile) -> Iterator[Finding]:
        for name, first, last, is_shared in cc_binary_calls(changed.content):
            touched = any(first <= line <= last for line in changed.added_lines)
            if touched and not is_shared:
                yield self._finding(changed.path, first, name)

    def _finding(self, path: str, line: int, name: str) -> Finding:
        return Finding(
            self.name,
            Severity.ERROR,
            f"cc_binary '{name}' builds an executable without the Windows UTF-8 "
            "activeCodePage manifest.",
            "Use cc_binary_with_manifest, loaded from "
            "//emulator/tools:cc_binary_with_manifest.bzl. Only plugins with "
            f"linkshared = True may stay on cc_binary ({CC_BINARY_MANIFEST_BUG}).",
            path,
            line,
        )


_CATALOG_BY_NAME: dict[str, Mapping[str, str]] = {
    entry["name"]: entry for entry in REUSABLE_LIBS_CATALOG
}


def _catalog_advice(names: Sequence[str]) -> str:
    """Formats `Use <namespace> (<target>, "<header>")` advice from the goldfish catalog."""
    advice = [
        f"{entry['namespace']} ({entry['bazel_target']}, \"{entry['header']}\")"
        for entry in (_CATALOG_BY_NAME[name] for name in names)
    ]
    return "Use " + " or ".join(advice) + "."


def _catalog_package_dirs(names: Sequence[str]) -> tuple[str, ...]:
    """Returns `emulator/libs/<pkg>/` for the catalog entries, whose own code is exempt."""
    dirs = []
    for name in names:
        target = _CATALOG_BY_NAME[name]["bazel_target"]
        dirs.append(target.removeprefix("//").split(":", 1)[0].rstrip("/") + "/")
    return tuple(dirs)


@dataclass(frozen=True)
class ReuseRule:
    """A hand-rolled pattern that an existing `//emulator/libs` target already covers."""

    rule_id: str
    pattern: re.Pattern[str]
    problem: str
    catalog_names: tuple[str, ...]
    severity: Severity = Severity.WARNING
    goldfish_only: bool = True
    other_repo_remediation: str = ""
    file_hint: re.Pattern[str] | None = None


REUSE_RULES: tuple[ReuseRule, ...] = (
    ReuseRule(
        "raw-fstream",
        RAW_FSTREAM_PATTERN,
        "Raw std::ifstream/std::ofstream fails on Windows paths with non-ASCII characters.",
        ("file",),
        severity=Severity.ERROR,
        goldfish_only=False,
        other_repo_remediation=(
            "Use the repository's UTF-8 file helpers, such as android_fopen from "
            "android/utils/file_io.h in external/qemu."
        ),
    ),
    ReuseRule(
        "raw-env",
        re.compile(
            r"\b(?:std::)?(?:getenv|secure_getenv|setenv|unsetenv|putenv|_wgetenv|_putenv)\s*\("
            r"|\bGetEnvironmentVariable[AW]?\s*\("
        ),
        "Reads or writes the process environment directly, which unit tests cannot fake.",
        ("system", "test_system"),
    ),
    ReuseRule(
        "raw-socket",
        re.compile(
            r"\b(?:AF_INET6?|SOCK_STREAM|SOCK_DGRAM|INADDR_ANY|WSAStartup)\b"
            r"|\bstruct\s+sockaddr(?:_in6?)?\b"
            r"|#\s*include\s*<(?:sys/socket\.h|netinet/in\.h|arpa/inet\.h|winsock2\.h|ws2tcpip\.h)>"
        ),
        "Uses raw BSD sockets instead of the shared async socket and endpoint helpers.",
        ("async", "network"),
    ),
    ReuseRule(
        "manual-http-server",
        re.compile(r'"HTTP/1\.[01] \d{3}|\bhttplib::Server\b|\bMHD_start_daemon\b|\bmg_start\s*\('),
        "Implements an HTTP server by hand.",
        ("http",),
    ),
    ReuseRule(
        "manual-http-client",
        re.compile(r"\bcurl_easy_(?:init|perform)\s*\(|\bhttplib::Client\b"),
        "Implements an HTTP client by hand.",
        ("http_client",),
    ),
    ReuseRule(
        "manual-ini-parsing",
        re.compile(r"\.find(?:_first_of)?\(\s*(?:'='|\"=\")"),
        "Splits key=value lines by hand instead of using the shared INI parser.",
        ("ini_file",),
        file_hint=re.compile(r"\.ini\b|\bini\b", re.IGNORECASE),
    ),
    ReuseRule(
        "win32-shim",
        re.compile(r"^\s*#\s*(?:if|ifdef|ifndef|elif)\b.*\b(?:_WIN32|_WIN64|_MSC_VER)\b"),
        "Adds a platform-specific #if branch that a shared cross-platform helper may already cover.",
        ("file", "system"),
    ),
)


class LibraryReuseCheck(PreUploadCheck):
    """Flags hand-rolled sockets, servers, parsers, file I/O, env access, and _WIN32 shims."""

    name = CHECK_LIBRARY_REUSE
    title = "//emulator/libs reuse"

    def run(self, target: PreUploadTarget) -> list[Finding]:
        rules = [r for r in REUSE_RULES if target.is_goldfish or not r.goldfish_only]
        cpp_files = [f for f in target.files if f.is_cpp]
        return [
            finding
            for changed in cpp_files
            for rule in rules
            for finding in self._rule_findings(rule, changed, target.is_goldfish)
        ]

    def _rule_findings(self, rule: ReuseRule, changed: ChangedFile,
                       is_goldfish: bool) -> Iterator[Finding]:
        if is_goldfish and changed.path.startswith(_catalog_package_dirs(rule.catalog_names)):
            return
        if rule.file_hint is not None and not rule.file_hint.search(changed.content):
            return
        remediation = (
            _catalog_advice(rule.catalog_names) if is_goldfish else rule.other_repo_remediation
        )
        for line_no, text in sorted(changed.added_lines.items()):
            if text.lstrip().startswith(("//", "/*", "*")):
                continue
            if rule.pattern.search(text):
                yield Finding(
                    self.name,
                    rule.severity,
                    f"{rule.problem} Found: '{snippet_text(text)}' ({rule.rule_id}).",
                    remediation,
                    changed.path,
                    line_no,
                )


class FormalSpecSyncCheck(PreUploadCheck):
    """Screens stray/0-byte formal specs and enforces monotonic verification manifests."""

    name = CHECK_FORMAL_SPEC_HYGIENE
    title = "Formal spec hygiene"

    def __init__(
        self,
        provider: FormalHygieneProvider | None = None,
        *,
        git_service: GitService | None = None,
    ) -> None:
        self._provider = provider
        self._git_service = git_service

    def run(self, target: PreUploadTarget) -> list[Finding]:
        res = run_formal_spec_hygiene(
            commit=target.commit,
            repo_root=target.repo_root,
            diff_text=target.diff_text,
            files=target.files,
            diff_spans=target.diff_spans,
            provider=self._provider,
            git_service=self._git_service,
        )
        default_fix = (
            f"Register non-empty formal specs in {res.resolved_manifest_path} "
            "and keep manifest obligations monotonic.")
        return [
            Finding(
                self.name,
                Severity.ERROR,
                v.message,
                v.remediation or default_fix,
                v.path,
            ) for v in res.violation_details
        ]


def default_pre_upload_checks(
    *,
    git_service: GitService | None = None,
) -> tuple[PreUploadCheck, ...]:
    """Builds the default pre-upload checks scoped to `git_service`."""
    return (
        CommitMessageCheck(),
        CcBinaryManifestCheck(),
        ErrorMessageCheck(),
        LibraryReuseCheck(),
        FormalSpecSyncCheck(git_service=git_service),
        # `FormalSpecSyncCheck` already reports spec hygiene for the commit.
        StateProofReceiptCheck(enforce_hygiene=False),
    )


CHECK_NAMES: tuple[str, ...] = tuple(
    check.name for check in default_pre_upload_checks())

__all__ = [
    "CC_BINARY_MANIFEST_BUG",
    "CHECK_NAMES",
    "CHECK_STATE_PROOF_RECEIPT",
    "CcBinaryManifestCheck",
    "CommitMessageCheck",
    "ErrorMessageCheck",
    "FormalSpecSyncCheck",
    "LibraryReuseCheck",
    "REUSE_RULES",
    "ReuseRule",
    "StateProofReceiptCheck",
    "cc_binary_calls",
    "default_pre_upload_checks",
]
