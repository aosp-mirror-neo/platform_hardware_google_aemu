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
"""Shared Layer-2 input normalization and formatting helpers for dialects."""

from __future__ import annotations

from collections.abc import Iterable
import os
from pathlib import Path

from lib.commit_dialects import (
    CommitDialect,
    DEFAULT_COMMIT_DIALECT,
    DIALECT_SPECS,
    DialectSpec,
    UNIVERSAL_FORBIDDEN_EQ_TRAILERS,
    coerce_commit_dialect,
    resolve_commit_dialect,
)


def optional_nonblank_str(value: object) -> str | None:
    """Returns trimmed text if `value` is a non-blank `str`, else `None`."""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def require_optional_str(value: object, field_name: str) -> str | None:
    """Returns `value` if it is `str` or `None`, else raises `TypeError`."""
    if value is not None and not isinstance(value, str):
        raise TypeError(
            f"Expected str for '{field_name}'; got {type(value).__name__}."
        )
    return value


def normalize_optional_dialect(dialect: object) -> object:
    """Returns `None` for unset or blank-string dialects; preserves bad types.

    Preserves `CommitDialect` (`str` enum subclass) without downgrading to
    plain `str`. Non-string invalid types (such as `int`) are returned verbatim
    so callers fail closed with `TypeError` instead of silently falling back.
    """
    if isinstance(dialect, str) and not isinstance(dialect, CommitDialect):
        cleaned = dialect.strip()
        return cleaned or None
    return dialect


def optional_repo_path(value: object) -> Path | str | None:
    """Returns `value` (preserving literal path whitespace) if non-blank, else `None`."""
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, os.PathLike):
        raw = os.fspath(value)
        if isinstance(raw, str) and raw.strip():
            return Path(raw)
    return None


def first_repo_path(*candidates: object) -> Path | str | None:
    """Returns the first non-blank `str`/`PathLike` entry in `candidates`."""
    for raw in candidates:
        cand = optional_repo_path(raw)
        if cand is not None:
            return cand
    return None


def _has_dialect_identity(
    project_name: object = None,
    rel_path: object = None,
) -> bool:
    """Returns True if `project_name` or `rel_path` is a non-blank `str`."""
    return (
        optional_nonblank_str(project_name) is not None
        or optional_nonblank_str(rel_path) is not None
    )


def pick_workspace_repo_path(
    *candidates: object,
    project_name: object = None,
    rel_path: object = None,
    env_var: str = "WORKSPACE_DIR",
) -> Path | str | None:
    """Returns first non-blank repo path, falling back to `env_var` only without identity."""
    env_repo = (
        None
        if _has_dialect_identity(project_name, rel_path)
        else os.environ.get(env_var)
    )
    return first_repo_path(*candidates, env_repo)


def _is_current_dir_path(raw: os.PathLike[str] | str) -> bool:
    """Returns True only for relative current-dir forms (`.`, `./`, `.\\`, `.//`, `./.`)."""
    raw_str = os.fspath(raw)
    if not isinstance(raw_str, str) or not raw_str:
        return False
    norm = raw_str.replace("\\", "/")
    if norm.startswith("/"):
        return False
    parts = norm.split("/")
    return "." in parts and all(part in ("", ".") for part in parts)


def select_target_repo_path(
    manifest_repo: object,
    caller_repo: object = None,
    *,
    isolate_cwd: bool = False,
) -> Path | str | None:
    """Selects effective repo path, dropping relative CWD forms if isolated.

    Prefers a non-blank `manifest_repo`, then `caller_repo`. When `isolate_cwd`
    is True (e.g. remote `gerrit_cl` targets), relative current-directory
    `caller_repo` values (`.`, `./`, etc.) are ignored and `None` is returned
    instead of falling back to `"."`. When `isolate_cwd` is False and neither
    candidate is set, falls back to `"."`.
    """
    chosen_manifest = optional_repo_path(manifest_repo)
    if chosen_manifest is not None:
        return chosen_manifest
    chosen_caller = optional_repo_path(caller_repo)
    if chosen_caller is not None and not (
        isolate_cwd and _is_current_dir_path(chosen_caller)
    ):
        return chosen_caller
    return None if isolate_cwd else "."


def expand_repo_path(
    raw: os.PathLike[str] | str,
    *,
    resolve: bool = False,
    label: str = "repository path",
) -> Path:
    """Expands `~` (and optionally resolves) `raw`, preserving path whitespace.

    Literal leading and trailing whitespace on non-blank `str` and
    `os.PathLike` values is preserved so POSIX directory names containing
    whitespace round-trip identically.

    Raises:
        TypeError: If `raw` is not `str` or a `str`-valued `os.PathLike`.
        ValueError: If `raw` is empty/whitespace-only, contains a NUL byte,
            cannot expand `~` (e.g. `~unknownuser`), or fails `Path.resolve()`.
    """
    raw_text = os.fspath(raw)
    if not isinstance(raw_text, str):
        raise TypeError(
            f"Expected str or str-valued PathLike for {label}; "
            f"got {type(raw).__name__}."
        )
    if not raw_text or not raw_text.strip():
        raise ValueError(f"Invalid {label} {raw_text!r}: path is empty.")
    if "\x00" in raw_text:
        raise ValueError(
            f"Invalid {label} {raw_text!r}: embedded null byte in path."
        )
    try:
        expanded = Path(raw_text).expanduser()
        return expanded.resolve() if resolve else expanded
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Invalid {label} {raw_text!r}: {exc}") from exc


def resolve_dialect_input(
    dialect: object = None,
    *,
    repo_root: object = None,
    project_name: object = None,
    rel_path: object = None,
    path_label: str = "repository path",
) -> tuple[DialectSpec, str]:
    """Resolves `(DialectSpec, source)` in precedence order.

    Precedence:
    1. Non-blank `dialect` (`source="explicit_dialect"`).
    2. Non-blank `project_name` matching a rule (`source="explicit_project"`).
    3. Non-blank `rel_path` matching a rule (`source="explicit_rel_path"`).
    4. Non-blank `repo_root` expanded and resolved via `expand_repo_path`
       (`source` from `lib.commit_dialects.resolve_commit_dialect`).
    5. Default fallback `DIALECT_SPECS[DEFAULT_COMMIT_DIALECT]`
       (`source="default"`).

    Blank/whitespace strings are treated as unset, and non-string optional
    values for `project_name`/`rel_path` or unsupported `repo_root` values are
    ignored safely. Short-circuits before expanding, resolving, or validating
    `repo_root` whenever `dialect`, `project_name`, or `rel_path` matches an
    earlier rule.

    Raises:
        TypeError: If `dialect` is a non-`None` unsupported type (e.g. `int`).
        ValueError: If `dialect` is an unknown dialect string, or if
            `repo_root` cannot be expanded or resolved (`~unknownuser`, NUL).
    """
    norm_dialect = normalize_optional_dialect(dialect)
    if norm_dialect is not None:
        if isinstance(norm_dialect, (CommitDialect, DialectSpec, str)):
            return coerce_commit_dialect(norm_dialect), "explicit_dialect"
        raise TypeError(
            "Expected CommitDialect, DialectSpec, str, or None; got "
            f"{type(norm_dialect).__name__}."
        )
    proj = optional_nonblank_str(project_name)
    rel = optional_nonblank_str(rel_path)
    if proj is not None or rel is not None:
        early = resolve_commit_dialect(None, project_name=proj, rel_path=rel)
        if early.source != "default":
            return early.spec, early.source
    raw_repo = optional_repo_path(repo_root)
    if raw_repo is not None:
        repo = expand_repo_path(raw_repo, resolve=True, label=path_label)
        res = resolve_commit_dialect(repo, project_name=proj, rel_path=rel)
        return res.spec, res.source
    return DIALECT_SPECS[DEFAULT_COMMIT_DIALECT], "default"


def format_dialect_names(*, backticks: bool = False) -> str:
    """Formats supported `CommitDialect` identifiers for docs/help/schemas."""
    if backticks:
        return ", ".join(f"`{member.value}`" for member in CommitDialect)
    return ", ".join(member.value for member in CommitDialect)


def format_forbidden_eq_trailers(
    trailers: Iterable[str] = UNIVERSAL_FORBIDDEN_EQ_TRAILERS,
    *,
    backticks: bool = True,
) -> str:
    """Formats sorted `KEY=` forbidden trailer names from a dialect set."""
    items = sorted({t.strip().upper() for t in trailers if t.strip()})
    if backticks:
        return ", ".join(f"`{name}=`" for name in items)
    return ", ".join(f"{name}=" for name in items)


def format_forbidden_colon_trailers(
    trailers: Iterable[str],
    *,
    backticks: bool = True,
) -> str:
    """Formats sorted `Key:` forbidden colon-trailer names."""
    items = sorted({t.strip().title() for t in trailers if t.strip()})
    if backticks:
        return ", ".join(f"`{name}:`" for name in items)
    return ", ".join(f"{name}:" for name in items)


__all__ = [
    "expand_repo_path",
    "first_repo_path",
    "format_dialect_names",
    "format_forbidden_colon_trailers",
    "format_forbidden_eq_trailers",
    "normalize_optional_dialect",
    "optional_nonblank_str",
    "optional_repo_path",
    "pick_workspace_repo_path",
    "require_optional_str",
    "resolve_dialect_input",
    "select_target_repo_path",
]
