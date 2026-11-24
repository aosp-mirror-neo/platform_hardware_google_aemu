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
"""Pure zero-I/O value types, AST constants, and ratchet tightness math."""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import Any, Final

__PURE_ZERO_IO__: Final[bool] = True

DEFAULT_MAX_FILE_LOC: Final[int] = 480

SUBPROCESS_CALL_ATTRS: Final[frozenset[str]] = frozenset({
    "Popen",
    "call",
    "check_call",
    "check_output",
    "getoutput",
    "getstatusoutput",
    "run",
})

SYS_PATH_MUTATION_ATTRS: Final[frozenset[str]] = frozenset({
    "append",
    "clear",
    "extend",
    "insert",
    "pop",
    "remove",
})

LIBRARY_DIR_PREFIXES: Final[tuple[str, ...]] = (
    "src/core/",
    "src/clients/",
    "src/lib/",
    "src/targets/",
    "src/prebuilts/",
    "src/install/",
)

FORBIDDEN_STDLIB_IO_MODULES: Final[frozenset[str]] = frozenset({
    "ctypes",
    "fcntl",
    "glob",
    "http",
    "importlib",
    "io",
    "mmap",
    "msvcrt",
    "os",
    "shutil",
    "socket",
    "sqlite3",
    "ssl",
    "subprocess",
    "tempfile",
    "urllib",
})

FORBIDDEN_ZERO_IO_BUILTINS: Final[frozenset[str]] = frozenset({
    "__import__",
    "compile",
    "eval",
    "exec",
    "input",
    "open",
})

FORBIDDEN_PATHLIB_CLASSES: Final[frozenset[str]] = frozenset({
    "Path",
    "PosixPath",
    "WindowsPath",
})

DYNAMIC_IMPORTLIB_ATTRS: Final[frozenset[str]] = frozenset({
    "import_module",
    "load_module",
    "spec_from_file_location",
})


def _freeze_str_map(
    raw: Mapping[str, Sequence[str] | AbstractSet[str]],
) -> Mapping[str, frozenset[str]]:
    """Deep-freezes a mapping of string keys to frozenset values."""
    frozen: dict[str, frozenset[str]] = {}
    for key, values in raw.items():
        if isinstance(values, str):
            raise TypeError(
                f"Expected sequence/set of str for {key!r}, got str")
        frozen[str(key)] = frozenset(str(v) for v in values)
    return MappingProxyType(frozen)


@dataclass(frozen=True)
class LayerImportPolicy:
    """Declarative deep-frozen import constraint for one architectural layer."""

    policy_id: str
    path_prefixes: tuple[str, ...] = ()
    exact_paths: frozenset[str] = frozenset()
    excluded_prefixes: tuple[str, ...] = ()
    excluded_exact_paths: frozenset[str] = frozenset()
    allowed_top_level: frozenset[str] = frozenset()
    forbidden_top_level: frozenset[str] = frozenset()
    allow_stdlib: bool = True
    scoped_optional_top_level: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({}))
    scoped_dotted_allowlists: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({}))
    inherits_scoped_dotted_from: tuple[str, ...] = ()
    derive_self_dotted_package: str = ""
    forbidden_dotted_prefixes: frozenset[str] = frozenset()
    min_matched_files: int = 0
    allow_empty_until_present: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "path_prefixes", tuple(self.path_prefixes))
        object.__setattr__(self, "exact_paths", frozenset(self.exact_paths))
        object.__setattr__(self, "excluded_prefixes",
                           tuple(self.excluded_prefixes))
        object.__setattr__(self, "excluded_exact_paths",
                           frozenset(self.excluded_exact_paths))
        object.__setattr__(self, "allowed_top_level",
                           frozenset(self.allowed_top_level))
        object.__setattr__(self, "forbidden_top_level",
                           frozenset(self.forbidden_top_level))
        object.__setattr__(self, "scoped_optional_top_level",
                           _freeze_str_map(self.scoped_optional_top_level))
        object.__setattr__(self, "scoped_dotted_allowlists",
                           _freeze_str_map(self.scoped_dotted_allowlists))
        object.__setattr__(self, "inherits_scoped_dotted_from",
                           tuple(self.inherits_scoped_dotted_from))
        object.__setattr__(self, "forbidden_dotted_prefixes",
                           frozenset(self.forbidden_dotted_prefixes))


@dataclass(frozen=True)
class ResolvedImportEdge:
    """Canonical representation of one Python import statement or edge."""

    source_rel_path: str
    lineno: int
    canonical_target_paths: tuple[str, ...]
    base_module: str
    symbol_qualified_modules: frozenset[str] = frozenset()
    is_relative: bool = False
    is_wildcard: bool = False
    is_dynamic: bool = False
    is_src_prefixed: bool = False
    in_type_checking: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "canonical_target_paths",
                           tuple(self.canonical_target_paths))
        object.__setattr__(self, "symbol_qualified_modules",
                           frozenset(self.symbol_qualified_modules))


@dataclass(frozen=True)
class ModulePolicyMarkers:
    """Module-level declarative policy marker constants parsed from AST."""

    pure_zero_io: bool = False
    gate_closure_entrypoint: bool = False
    forbidden_dotted_imports: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "forbidden_dotted_imports",
                           tuple(self.forbidden_dotted_imports))


@dataclass(frozen=True)
class FileAstReport:
    """Immutable AST report collected for a single Python source file."""

    rel_path: str
    subprocess_lines: tuple[int, ...] = ()
    unencoded_text_lines: tuple[int, ...] = ()
    sys_path_lines: tuple[int, ...] = ()
    exit_lines: tuple[int, ...] = ()
    imported_modules: frozenset[str] = frozenset()
    import_edges: tuple[ResolvedImportEdge, ...] = ()
    dynamic_import_lines: tuple[int, ...] = ()
    markers: ModulePolicyMarkers = field(default_factory=ModulePolicyMarkers)
    line_count: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "subprocess_lines",
                           tuple(self.subprocess_lines))
        object.__setattr__(self, "unencoded_text_lines",
                           tuple(self.unencoded_text_lines))
        object.__setattr__(self, "sys_path_lines", tuple(self.sys_path_lines))
        object.__setattr__(self, "exit_lines", tuple(self.exit_lines))
        object.__setattr__(self, "imported_modules",
                           frozenset(self.imported_modules))
        object.__setattr__(self, "import_edges", tuple(self.import_edges))
        object.__setattr__(self, "dynamic_import_lines",
                           tuple(self.dynamic_import_lines))


def find_ceiling_violations(
    actual_lines_by_file: Mapping[str, Sequence[int]],
    ceilings: Mapping[str, int],
    *,
    category: str,
    remediation: str,
) -> list[str]:
    """Returns violation strings when any file exceeds its ratchet ceiling."""
    violations: list[str] = []
    for rel_path, lines in sorted(actual_lines_by_file.items()):
        if not lines:
            continue
        allowed = ceilings.get(rel_path, 0)
        if len(lines) > allowed:
            line_list = ", ".join(f"L{ln}" for ln in lines)
            violations.append(
                f"{rel_path}: found {len(lines)} {category} at {line_list} "
                f"(ratchet ceiling is {allowed}). {remediation}")
    return violations


def find_exact_ratchet_mismatches(
    actual_counts_by_file: Mapping[str, int],
    ceilings: Mapping[str, int],
    existing_rel_paths: AbstractSet[str],
    *,
    category: str,
    remediation: str,
) -> list[str]:
    """Bidirectional exact tightness check (`actual == ceiling`, `>= 1`)."""
    violations: list[str] = []
    for rel_path, ceiling in sorted(ceilings.items()):
        if ceiling < 1:
            violations.append(
                f"{rel_path}: stale {category} ceiling {ceiling} must be >= 1; "
                "remove zero-count entries.")
            continue
        if rel_path not in existing_rel_paths:
            violations.append(
                f"{rel_path}: orphaned {category} ceiling {ceiling} refers to "
                "a missing/deleted file; remove entry.")
            continue
        actual = actual_counts_by_file.get(rel_path, 0)
        if actual < ceiling:
            hint = ("delete entry"
                    if actual == 0 else f"tighten ceiling to {actual}")
            violations.append(f"{rel_path}: un-tightened {category} slack "
                              f"(actual {actual} < ceiling {ceiling}); {hint}.")
    for rel_path, actual in sorted(actual_counts_by_file.items()):
        if actual <= 0:
            continue
        allowed = ceilings.get(rel_path, 0)
        if actual > allowed:
            violations.append(
                f"{rel_path}: found {actual} {category} (ceiling {allowed}). "
                f"{remediation}")
    return violations


def assert_exact_ratchet_tightness(
    actual_counts_by_file: Mapping[str, int],
    ceilings: Mapping[str, int],
    existing_rel_paths: AbstractSet[str],
    *,
    category: str,
    remediation: str,
) -> None:
    """Raises `AssertionError` if any ceiling is missing, stale, or loose."""
    violations = find_exact_ratchet_mismatches(
        actual_counts_by_file,
        ceilings,
        existing_rel_paths,
        category=category,
        remediation=remediation,
    )
    if violations:
        raise AssertionError("\n".join(violations))


def find_oversized_file_violations(
    loc_by_file: Mapping[str, int],
    legacy_max_loc: Mapping[str, int],
    *,
    default_max_loc: int = DEFAULT_MAX_FILE_LOC,
) -> list[str]:
    """Checks monotonic `actual_loc <= max_loc` without slack failures."""
    violations: list[str] = []
    for rel_path, actual_loc in sorted(loc_by_file.items()):
        limit = legacy_max_loc.get(rel_path, default_max_loc)
        if actual_loc > limit:
            origin = "legacy cap" if rel_path in legacy_max_loc else "max cap"
            violations.append(
                f"{rel_path}: {actual_loc} LOC exceeds {origin} {limit} LOC.")
    return violations


_POLICY_FIELDS: Final[tuple[str, ...]] = tuple(
    f.name for f in fields(LayerImportPolicy))
_POLICY_STR_FIELDS: Final[frozenset[str]] = frozenset(
    {"policy_id", "derive_self_dotted_package"})
_POLICY_BOOL_FIELDS: Final[frozenset[str]] = frozenset(
    {"allow_stdlib", "allow_empty_until_present"})
_POLICY_STR_MAP_FIELDS: Final[frozenset[str]] = frozenset(
    {"scoped_optional_top_level", "scoped_dotted_allowlists"})
_POLICY_STR_SEQ_FIELDS: Final[frozenset[str]] = frozenset({
    "path_prefixes",
    "exact_paths",
    "excluded_prefixes",
    "excluded_exact_paths",
    "allowed_top_level",
    "forbidden_top_level",
    "inherits_scoped_dotted_from",
    "forbidden_dotted_prefixes",
})


class PolicyAstNodeError(ValueError):
    """`ValueError` subclass attaching the failing AST node's 1-based line."""

    def __init__(self, message: str, lineno: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.lineno = lineno


def _check_str_coll(value: Any, field_name: str, ln: int) -> None:
    if not isinstance(value, (tuple, list, set, frozenset)):
        raise PolicyAstNodeError(
            f"LayerImportPolicy.{field_name} expects sequence/set of str, "
            f"got {type(value).__name__}", ln)
    for item in value:
        if not isinstance(item, str):
            raise PolicyAstNodeError(
                f"LayerImportPolicy.{field_name} items must be str, "
                f"got {type(item).__name__}", ln)


def _check_str_map(value: Any, field_name: str, ln: int) -> None:
    if not isinstance(value, Mapping):
        raise PolicyAstNodeError(
            f"LayerImportPolicy.{field_name} must be mapping, got "
            f"{type(value).__name__}", ln)
    for mk, mv in value.items():
        if not isinstance(mk, str):
            raise PolicyAstNodeError(
                f"LayerImportPolicy.{field_name} key must be str, got "
                f"{type(mk).__name__}", ln)
        _check_str_coll(mv, f"{field_name}[{mk!r}]", ln)


def _validate_policy_field(name: str, val: Any, ln: int) -> None:
    if name in _POLICY_STR_FIELDS:
        if not isinstance(val, str):
            raise PolicyAstNodeError(
                f"LayerImportPolicy.{name} must be str, got "
                f"{type(val).__name__}", ln)
    elif name in _POLICY_STR_SEQ_FIELDS:
        _check_str_coll(val, name, ln)
    elif name in _POLICY_STR_MAP_FIELDS:
        _check_str_map(val, name, ln)
    elif name in _POLICY_BOOL_FIELDS:
        if not isinstance(val, bool):
            raise PolicyAstNodeError(
                f"LayerImportPolicy.{name} must be bool, got "
                f"{type(val).__name__}", ln)
    elif name == "min_matched_files" and (isinstance(val, bool)
                                          or not isinstance(val, int)):
        raise PolicyAstNodeError(
            f"LayerImportPolicy.min_matched_files must be int, got "
            f"{type(val).__name__}", ln)


def validate_and_build_layer_import_policy(
    args: Sequence[Any],
    kwargs: Mapping[str, Any],
    *,
    lineno: int = 0,
) -> LayerImportPolicy:
    """Validates all literal `LayerImportPolicy` fields before construction."""
    if len(args) > len(_POLICY_FIELDS):
        raise PolicyAstNodeError(
            f"LayerImportPolicy takes <= {len(_POLICY_FIELDS)} positional "
            f"args, got {len(args)}", lineno)
    bound: dict[str, Any] = dict(zip(_POLICY_FIELDS, args))
    for k, val in kwargs.items():
        if k not in _POLICY_FIELDS:
            raise PolicyAstNodeError(
                f"invalid LayerImportPolicy keyword {k!r}", lineno)
        if k in bound:
            raise PolicyAstNodeError(
                f"LayerImportPolicy got multiple values for {k!r}", lineno)
        bound[k] = val
    if "policy_id" not in bound:
        raise PolicyAstNodeError(
            "LayerImportPolicy missing required 'policy_id'", lineno)
    for name, val in bound.items():
        _validate_policy_field(name, val, lineno)
    try:
        return LayerImportPolicy(*args, **kwargs)
    except (TypeError, ValueError, AttributeError) as exc:
        raise PolicyAstNodeError(f"invalid LayerImportPolicy: {exc}",
                                 lineno) from exc
