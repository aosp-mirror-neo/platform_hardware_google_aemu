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
"""Pure zero-I/O value types and constants for AST ratchet comparisons."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import threading
from types import MappingProxyType
from typing import Any, Final
import warnings

from core.architecture_eval import (
    MARKER_BINDING_NAMES as MARKER_BINDING_NAMES,
    MAX_POLICY_AST_DEPTH,
)

__PURE_ZERO_IO__: Final[bool] = True

COMMIT_MSG_FILE: Final[str] = "/COMMIT_MSG"
ARCH_POLICIES_REL_PATH: Final[str] = "src/core/architecture_policies.py"
MANIFEST_REL_PATH: Final[str] = "src/lib/formal/manifest.py"
BUILD_BAZEL_REL_PATH: Final[str] = "BUILD.bazel"

MAX_AST_EVAL_DEPTH: Final[int] = MAX_POLICY_AST_DEPTH

MANIFEST_GLOB_KEYS: Final[tuple[str, ...]] = (
    "RETIRED_PATHS",
    "BASE_GATE_CLOSURE_ENTRYPOINTS",
    "PROTECTED_GUARD_TEST_GLOBS",
    "VERIFIER_SELF_MODIFICATION_GLOBS",
)
DEFAULT_ALLOWED_RECORD_CALLS: Final[frozenset[str]] = frozenset({
    "ProtectedPackageBoundary",
})
CEILING_MAP_NAMES: Final[tuple[str, ...]] = (
    "RAW_SUBPROCESS_CEILINGS",
    "SYS_PATH_MUTATION_CEILINGS",
    "LIBRARY_EXIT_CEILINGS",
    "ALL_EXIT_CEILINGS",
)
NON_EXPANDING_PATH_SET_NAMES: Final[tuple[str, ...]] = (
    "AUTHORIZED_DYNAMIC_BOOTSTRAP_PATHS",
    "LEGACY_COMMAND_DYNAMIC_IMPORT_PATHS",
    "LEGACY_UNRATCHETED_LIB_MODULES",
    "LEGACY_SOURCE_DIRECTORY_IMPORTERS",
)
ARCH_POLICY_TARGET_NAMES: Final[frozenset[str]] = frozenset({
    "AUTHORIZED_ADAPTER_CEILING_CAPS",
    "LAYER_IMPORT_POLICIES",
    "OVERSIZED_LEGACY_FILE_MAX_LOC",
    "RETIRED_PATHS",
    *CEILING_MAP_NAMES,
    *NON_EXPANDING_PATH_SET_NAMES,
})
SUPERPROJECT_MOUNT_PREFIX: Final[str] = "hardware/google/aemu/"
TOOL_MOUNT_PREFIXES: Final[tuple[str, ...]] = (
    "hardware/google/aemu/tools/emu-dev-cli/",
    "tools/emu-dev-cli/",
)


@dataclass(frozen=True)
class PolicyEvalError:
    """Immutable fail-closed diagnostic emitted by AST policy evaluation."""

    path: str
    lineno: int
    binding: str
    message: str


@dataclass(frozen=True)
class PolicyRecordCall:
    """Immutable record preserving an allowlisted literal constructor call."""

    name: str
    args: tuple[Any, ...] = ()
    kwargs: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "args", tuple(self.args))
        object.__setattr__(self, "kwargs", MappingProxyType(dict(self.kwargs)))


@dataclass(frozen=True)
class AstEvalResult:
    """Extracted top-level constant policy bindings and fail-closed errors."""

    values: Mapping[str, Any]
    lines: Mapping[str, int]
    errors: tuple[PolicyEvalError, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        object.__setattr__(self, "lines", MappingProxyType(dict(self.lines)))
        object.__setattr__(self, "errors", tuple(self.errors))

    @property
    def ok(self) -> bool:
        """Returns True when zero AST policy evaluation errors occurred."""
        return not self.errors


@dataclass(frozen=True)
class ManifestAstResult:
    """Extracted constant glob sets parsed strictly from `manifest.py` AST."""

    globs: Mapping[str, frozenset[str]]
    lines: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({}))
    errors: tuple[PolicyEvalError, ...] = ()

    def __post_init__(self) -> None:
        frozen = {k: frozenset(v) for k, v in self.globs.items()}
        object.__setattr__(self, "globs", MappingProxyType(frozen))
        object.__setattr__(self, "lines", MappingProxyType(dict(self.lines)))
        object.__setattr__(self, "errors", tuple(self.errors))

    @property
    def ok(self) -> bool:
        """Returns True when zero errors occurred extracting manifest globs."""
        return not self.errors


_WARNINGS_LOCK: Final[threading.Lock] = threading.Lock()
_BUILD_ANCHOR_SET_FIELDS: Final[tuple[str, ...]] = (
    "assignments",
    "py_libraries",
    "py_test_names",
    "js_test_names",
    "test_suites",
    "test_glob_patterns",
    "standalone_excludes",
    "standalone_targets",
    "py_test_excludes_literals",
    "py_test_excludes_refs",
    "core_only_excluded",
    "core_only_excluded_refs",
    "core_only_glob_patterns",
    "core_only_refs",
    "core_only_extra_literals",
    "all_tests_refs",
    "all_tests_literals",
    "py_test_kwargs_unpack",
    "duplicate_py_tests",
    "js_test_kwargs_unpack",
    "duplicate_js_tests",
)


@dataclass(frozen=True)
class BuildBazelAnchors:
    """Structural Starlark anchors parsed from `tools/emu-dev-cli/BUILD.bazel`."""

    assignments: frozenset[str] = frozenset()
    py_libraries: frozenset[str] = frozenset()
    js_test_names: frozenset[str] = frozenset()
    test_suites: frozenset[str] = frozenset()
    test_glob_patterns: frozenset[str] = frozenset()
    standalone_excludes: frozenset[str] = frozenset()
    standalone_targets: frozenset[str] = frozenset()
    py_test_excludes_literals: frozenset[str] = frozenset()
    py_test_excludes_refs: frozenset[str] = frozenset()
    core_only_excluded: frozenset[str] = frozenset()
    core_only_excluded_refs: frozenset[str] = frozenset()
    has_valid_all_py_test_glob: bool = False
    has_valid_core_only_glob: bool = False
    core_only_glob_patterns: frozenset[str] = frozenset()
    core_only_refs: frozenset[str] = frozenset()
    core_only_extra_literals: frozenset[str] = frozenset()
    has_all_py_test_comp: bool = False
    all_tests_refs: frozenset[str] = frozenset()
    all_tests_literals: frozenset[str] = frozenset()
    has_subset_guard: bool = False
    has_ratchet_exclusion_guard: bool = False
    duplicate_assigns: tuple[tuple[str, int], ...] = ()
    mutated_anchors: tuple[tuple[str, int, str], ...] = ()
    duplicate_all_tests: bool = False
    duplicate_py_test_comp: bool = False
    lines: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({}))
    errors: tuple[PolicyEvalError, ...] = ()
    py_test_names: frozenset[str] = frozenset()
    all_tests_comp_ast: str | None = None
    all_tests_locked_kwargs: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    py_test_comp_locked_kwargs: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    py_test_locked_kwargs: Mapping[str, Mapping[str, str]] = field(
        default_factory=lambda: MappingProxyType({}))
    py_test_kwargs_unpack: frozenset[str] = frozenset()
    duplicate_py_tests: frozenset[str] = frozenset()
    js_test_locked_kwargs: Mapping[str, Mapping[str, str]] = field(
        default_factory=lambda: MappingProxyType({}))
    js_test_kwargs_unpack: frozenset[str] = frozenset()
    duplicate_js_tests: frozenset[str] = frozenset()
    locked_kwarg_helpers: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        for attr in _BUILD_ANCHOR_SET_FIELDS:
            object.__setattr__(self, attr, frozenset(getattr(self, attr)))
        object.__setattr__(self, "duplicate_assigns",
                           tuple(self.duplicate_assigns))
        object.__setattr__(self, "mutated_anchors", tuple(self.mutated_anchors))
        object.__setattr__(self, "lines", MappingProxyType(dict(self.lines)))
        object.__setattr__(self, "errors", tuple(self.errors))
        object.__setattr__(self, "all_tests_locked_kwargs",
                           MappingProxyType(dict(self.all_tests_locked_kwargs)))
        object.__setattr__(
            self, "py_test_comp_locked_kwargs",
            MappingProxyType(dict(self.py_test_comp_locked_kwargs)))
        object.__setattr__(
            self, "locked_kwarg_helpers",
            MappingProxyType(dict(self.locked_kwarg_helpers)))
        for attr in ("py_test_locked_kwargs", "js_test_locked_kwargs"):
            frozen = {
                k: MappingProxyType(dict(v))
                for k, v in getattr(self, attr).items()
            }
            object.__setattr__(self, attr, MappingProxyType(frozen))

    @property
    def ok(self) -> bool:
        """Returns True when the Starlark file parsed with zero errors."""
        return not self.errors


@dataclass(frozen=True)
class RatchetViolation:
    """Immutable deterministic violation from a monotonic ratchet check."""

    code: str
    file_path: str
    line: int
    message: str
    suggested_fix: str
    category: str = "contracts"
    severity: str = "blocking"
    side: str | None = None

    def to_finding_dict(self) -> dict[str, Any]:
        """Serializes this violation as a Stage 0 review finding dict."""
        out: dict[str, Any] = {
            "file": self.file_path,
            "line": max(1, int(self.line)),
            "severity": self.severity,
            "category": self.category,
            "code": self.code,
            "message": self.message,
            "suggested_fix": self.suggested_fix,
        }
        if self.side in ("PARENT", "REVISION"):
            out["side"] = self.side
        return out


@dataclass(frozen=True)
class RatchetDiffSnapshot:
    """In-memory pre/post text snapshot for zero-subprocess ratchet audits."""

    pre_texts: Mapping[str, str]
    post_texts: Mapping[str, str]
    renamed_paths: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    deleted_paths: frozenset[str] = frozenset()
    protected_boundary_globs: frozenset[str] = frozenset()
    extra_retired_paths: frozenset[str] = frozenset()
    tool_mount_prefix: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "pre_texts",
                           MappingProxyType(dict(self.pre_texts)))
        object.__setattr__(self, "post_texts",
                           MappingProxyType(dict(self.post_texts)))
        object.__setattr__(self, "renamed_paths",
                           MappingProxyType(dict(self.renamed_paths)))
        object.__setattr__(self, "deleted_paths", frozenset(self.deleted_paths))
        object.__setattr__(self, "protected_boundary_globs",
                           frozenset(self.protected_boundary_globs))
        object.__setattr__(self, "extra_retired_paths",
                           frozenset(self.extra_retired_paths))


def normalize_posix_rel_path(raw_path: str) -> str:
    """Normalizes separators and collapses empty / `.` path segments."""
    parts = (raw_path or "").strip().replace("\\", "/").split("/")
    return "/".join(p for p in parts if p and p != ".")


def detect_tool_mount_prefix(paths: Iterable[str]) -> str:
    """Detects the most specific `emu-dev-cli` mount prefix present in `paths`."""
    norms = [normalize_posix_rel_path(p) for p in paths if p]
    for prefix in TOOL_MOUNT_PREFIXES:
        if any(n.startswith(prefix) for n in norms):
            return prefix
    return ""


def strip_tool_mount_prefix(raw_path: str, prefix: str) -> str | None:
    """Strips exact `prefix` from `raw_path`, returning `None` if outside root."""
    cleaned = normalize_posix_rel_path(raw_path)
    if not cleaned:
        return None
    norm_prefix = normalize_posix_rel_path(prefix)
    if norm_prefix:
        lead = f"{norm_prefix}/"
        if cleaned.startswith(lead):
            return cleaned[len(lead):] or None
        return None
    if cleaned.startswith(SUPERPROJECT_MOUNT_PREFIX):
        return None
    return cleaned


def normalize_tool_rel_path(raw_path: str) -> str:
    """Strips an exact `emu-dev-cli` mount prefix without aliasing repo root."""
    cleaned = normalize_posix_rel_path(raw_path)
    for prefix in TOOL_MOUNT_PREFIXES:
        if cleaned.startswith(prefix):
            return cleaned[len(prefix):]
    return cleaned


def is_production_python_path(norm_path: str) -> bool:
    """Matches `tools/emu-dev-cli/BUILD.bazel` `py_library` Python exclusions."""
    norm = normalize_posix_rel_path(norm_path)
    if not norm or not norm.lower().endswith(".py"):
        return False
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False
    if parts[0] == "tests" or norm.startswith("workflows/tests/"):
        return False
    fname = parts[-1].lower()
    return not (fname.endswith("_test.py") or fname.startswith("test_"))


def invert_renames(
    renamed_paths: Mapping[str, str] | None,
    *,
    mount_prefix: str | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Returns 1:1 `(old_to_new, new_to_old)` renames inside `mount_prefix`."""
    old_to_new: dict[str, str] = {}
    new_to_old: dict[str, str] = {}
    if not renamed_paths:
        return old_to_new, new_to_old
    pairs: list[tuple[str, str]] = []
    old_counts: dict[str, int] = {}
    new_counts: dict[str, int] = {}
    for old_raw, new_raw in renamed_paths.items():
        if mount_prefix is None:
            old_n = normalize_tool_rel_path(old_raw)
            new_n = normalize_tool_rel_path(new_raw)
        else:
            old_s = strip_tool_mount_prefix(old_raw, mount_prefix)
            new_s = strip_tool_mount_prefix(new_raw, mount_prefix)
            if old_s is None or new_s is None:
                continue
            old_n, new_n = old_s, new_s
        if old_n and new_n and old_n != new_n:
            pairs.append((old_n, new_n))
            old_counts[old_n] = old_counts.get(old_n, 0) + 1
            new_counts[new_n] = new_counts.get(new_n, 0) + 1
    for old_n, new_n in pairs:
        if old_counts[old_n] == 1 and new_counts[new_n] == 1:
            old_to_new[old_n] = new_n
            new_to_old[new_n] = old_n
    return old_to_new, new_to_old


def parse_module_safe(
    source_text: str,
    filename: str,
) -> tuple[ast.Module | None, PolicyEvalError | None]:
    """Parses Python/Starlark text via `ast.parse` without raising errors."""
    try:
        with _WARNINGS_LOCK:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                warnings.simplefilter("ignore", DeprecationWarning)
                return ast.parse(source_text, filename=filename), None
    except (SyntaxError, ValueError, RecursionError) as exc:
        ln = getattr(exc, "lineno", None) or 1
        msg = getattr(exc, "msg", None) or str(exc)
        return None, PolicyEvalError(filename, int(ln), "<module>",
                                     f"AST parse error: {msg}")


__all__ = [
    "ARCH_POLICIES_REL_PATH",
    "ARCH_POLICY_TARGET_NAMES",
    "AstEvalResult",
    "BUILD_BAZEL_REL_PATH",
    "BuildBazelAnchors",
    "CEILING_MAP_NAMES",
    "COMMIT_MSG_FILE",
    "DEFAULT_ALLOWED_RECORD_CALLS",
    "MANIFEST_GLOB_KEYS",
    "MANIFEST_REL_PATH",
    "MARKER_BINDING_NAMES",
    "MAX_AST_EVAL_DEPTH",
    "ManifestAstResult",
    "NON_EXPANDING_PATH_SET_NAMES",
    "PolicyEvalError",
    "PolicyRecordCall",
    "RatchetDiffSnapshot",
    "RatchetViolation",
    "SUPERPROJECT_MOUNT_PREFIX",
    "TOOL_MOUNT_PREFIXES",
    "detect_tool_mount_prefix",
    "invert_renames",
    "is_production_python_path",
    "normalize_posix_rel_path",
    "normalize_tool_rel_path",
    "parse_module_safe",
    "strip_tool_mount_prefix",
]
