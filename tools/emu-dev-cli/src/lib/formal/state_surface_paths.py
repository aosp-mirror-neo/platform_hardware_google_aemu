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
"""Pure zero-I/O path classification screens for Stage A state surface."""

from __future__ import annotations

from pathlib import PurePosixPath
import re
from typing import Final

from lib.commit_tree_index import glob_match_posix
from lib.dependency_graph_parsers import is_test_filename
from lib.formal.anchor_primitives import normalize_relative_path
from lib.formal.manifest import normalize_manifest_path

__PURE_ZERO_IO__: Final[bool] = True

CODE_REVIEW_EXTENSIONS: Final[frozenset[str]] = frozenset({
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hh",
    ".hpp",
    ".hxx",
    ".py",
    ".kt",
    ".kts",
    ".java",
    ".rs",
    ".go",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".sh",
    ".bash",
    ".mm",
    ".m",
    ".proto",
})

STATE_SURFACE_CODE_EXTENSIONS: Final[frozenset[str]] = (
    CODE_REVIEW_EXTENSIONS |
    frozenset({".inl", ".inc", ".pyi", ".mts", ".cts", ".mjs", ".cjs"}))

WORKFLOW_SPEC_GLOBS: Final[tuple[str, ...]] = (
    "workflows/**/workflow.yaml",
    "workflows/**/workflow.yml",
)

_THIRD_PARTY_OR_PREBUILT_RE: Final[re.Pattern[str]] = re.compile(
    r"^prebuilts/|(?:^|/)third_party/")
_TEST_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|/)(?:tests?|testing)/"
    r"|(?:_test|_tests|_unittest|_unittests)\.[A-Za-z0-9]+$"
    r"|(?:^|/)test_[^/]+$"
    r"|(?:^|/)[^/]+\.(?:test|spec)\.[A-Za-z0-9]+$")


def strip_repo_prefixes(raw_path: str) -> str:
    """Normalizes `raw_path` and strips optional superproject/subrepo roots."""
    return normalize_manifest_path(raw_path)


def is_workflow_spec_path(raw_path: str | None) -> bool:
    """Returns True for declarative `workflows/**/workflow.{yaml,yml}` specs."""
    if not raw_path or raw_path == "/dev/null":
        return False
    norm = normalize_relative_path(raw_path, label="workflow_path")
    stripped = strip_repo_prefixes(norm)
    return any(
        glob_match_posix(cand, pat)
        for cand in (norm, stripped)
        for pat in WORKFLOW_SPEC_GLOBS)


def is_code_or_workflow_path(raw_path: str | None) -> bool:
    """Returns True when `raw_path` is a code file or declarative workflow."""
    if not raw_path or raw_path == "/dev/null":
        return False
    if is_workflow_spec_path(raw_path):
        return True
    ext = PurePosixPath(normalize_relative_path(
        raw_path, label="code_path")).suffix.lower()
    return ext in STATE_SURFACE_CODE_EXTENSIONS


def is_third_party_or_prebuilt(raw_path: str | None) -> bool:
    """Returns True if `raw_path` lies under `third_party/` or `prebuilts/`."""
    if not raw_path or raw_path == "/dev/null":
        return False
    norm = strip_repo_prefixes(raw_path)
    return bool(_THIRD_PARTY_OR_PREBUILT_RE.search(norm))


def is_test_path(raw_path: str | None) -> bool:
    """Returns True when `raw_path` matches any supported language test path."""
    if not raw_path or raw_path == "/dev/null":
        return False
    norm = strip_repo_prefixes(raw_path)
    return bool(_TEST_PATH_RE.search(norm) or is_test_filename(norm))


__all__ = (
    "CODE_REVIEW_EXTENSIONS",
    "STATE_SURFACE_CODE_EXTENSIONS",
    "WORKFLOW_SPEC_GLOBS",
    "is_code_or_workflow_path",
    "is_test_path",
    "is_third_party_or_prebuilt",
    "is_workflow_spec_path",
    "strip_repo_prefixes",
)
