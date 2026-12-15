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
"""Pure zero-I/O path matching and `RETIRED_PATHS` extraction helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from lib.formal.policy_ast_eval import (
    extract_manifest_globs,
    extract_policy_bindings,
)
from lib.formal.policy_ast_types import (
    ARCH_POLICIES_REL_PATH,
    BUILD_BAZEL_REL_PATH,
    MANIFEST_REL_PATH,
    RatchetViolation,
    detect_tool_mount_prefix,
    is_production_python_path,
    normalize_posix_rel_path,
    normalize_tool_rel_path,
    strip_tool_mount_prefix,
)

__PURE_ZERO_IO__: Final[bool] = True

_RETIRED_TARGET: Final[frozenset[str]] = frozenset({"RETIRED_PATHS"})


def is_non_test_python(
    raw_path: str,
    *,
    mount_prefix: str | None = None,
) -> bool:
    """Returns True for production `.py` files under the active tool root."""
    if mount_prefix is None:
        norm = normalize_tool_rel_path(raw_path)
    else:
        stripped = strip_tool_mount_prefix(raw_path, mount_prefix)
        if stripped is None:
            return False
        norm = stripped
    return is_production_python_path(norm)


def find_by_norm(
    texts: Mapping[str, str],
    target_norm: str,
    *,
    mount_prefix: str | None = None,
) -> tuple[str, str] | None:
    """Returns `(raw_path, text)` matching `target_norm` under `mount_prefix`.

    Never lets an enclosing superproject/repo-root file (e.g. `BUILD.bazel`)
    shadow the mounted `tools/emu-dev-cli/BUILD.bazel`.
    """
    prefix = (detect_tool_mount_prefix(texts.keys())
              if mount_prefix is None else mount_prefix)
    exact_cand = f"{prefix}{target_norm}"
    if exact_cand in texts:
        return exact_cand, texts[exact_cand]
    matches = [
        raw_path for raw_path in sorted(texts)
        if strip_tool_mount_prefix(raw_path, prefix) == target_norm
    ]
    if not matches:
        return None
    for raw_path in matches:
        if normalize_posix_rel_path(raw_path) == exact_cand:
            return raw_path, texts[raw_path]
    return matches[0], texts[matches[0]]


def needs_blob_read(
    old_path: str | None,
    new_path: str | None,
    mount_prefix: str,
) -> bool:
    """Returns True when either side touches a ratchet-governed tool path."""
    for p in (old_path, new_path):
        if p is None:
            continue
        norm = strip_tool_mount_prefix(p, mount_prefix)
        if norm is None:
            continue
        if norm in (ARCH_POLICIES_REL_PATH, MANIFEST_REL_PATH,
                    BUILD_BAZEL_REL_PATH):
            return True
        if is_production_python_path(norm):
            return True
    return False


def _retired_paths_literal_error(
    raw: object,
    policy_path: str,
    ln: int,
) -> RatchetViolation | None:
    if not isinstance(raw, (frozenset, tuple)):
        return RatchetViolation(
            "RATCHET_POLICY_PARSE_ERROR", policy_path, ln,
            f"Invalid `RETIRED_PATHS` in `{policy_path}`: "
            f"expected set/sequence of str, got {raw!r} "
            f"({type(raw).__name__}).",
            "Keep `RETIRED_PATHS` as a literal `frozenset` of str.")
    for item in raw:
        if not isinstance(item, str):
            return RatchetViolation(
                "RATCHET_POLICY_PARSE_ERROR", policy_path, ln,
                f"Invalid `RETIRED_PATHS` entry in `{policy_path}`: "
                f"expected str, got {item!r} ({type(item).__name__}).",
                "Use literal string entries in `RETIRED_PATHS`.")
    return None


def _parse_policy_retired_paths(
    policy_text: str,
    policy_path: str,
    found: set[str],
    errs: list[RatchetViolation],
) -> None:
    res = extract_policy_bindings(
        policy_text, filename=policy_path, target_names=_RETIRED_TARGET)
    for err in res.errors:
        errs.append(
            RatchetViolation(
                "RATCHET_POLICY_PARSE_ERROR", policy_path, err.lineno,
                f"Unreadable `RETIRED_PATHS` in `{policy_path}`: "
                f"{err.message}.",
                "Keep `RETIRED_PATHS` as a pure literal AST set."))
    if "RETIRED_PATHS" not in res.values:
        return
    raw = res.values["RETIRED_PATHS"]
    bad = _retired_paths_literal_error(
        raw, policy_path, res.lines.get("RETIRED_PATHS", 1))
    if bad is not None:
        errs.append(bad)
        return
    found.update(normalize_tool_rel_path(x) for x in raw)


def extract_retired_paths_with_errors(
    policy_text: str | None,
    manifest_text: str | None,
    *,
    policy_path: str = ARCH_POLICIES_REL_PATH,
    manifest_path: str = MANIFEST_REL_PATH,
) -> tuple[frozenset[str], tuple[RatchetViolation, ...]]:
    """Extracts `RETIRED_PATHS` via AST, returning any fail-closed parse errors."""
    found: set[str] = set()
    errs: list[RatchetViolation] = []
    if policy_text is not None:
        _parse_policy_retired_paths(policy_text, policy_path, found, errs)
    if manifest_text is not None:
        m_res = extract_manifest_globs(manifest_text, filename=manifest_path)
        for err in m_res.errors:
            errs.append(
                RatchetViolation(
                    "RATCHET_MANIFEST_PARSE_ERROR", manifest_path, err.lineno,
                    f"Unreadable manifest constant `{err.binding}` in "
                    f"`{manifest_path}`: {err.message}.",
                    "Keep `manifest.py` constants as pure literal AST."))
        found.update(
            normalize_tool_rel_path(x)
            for x in m_res.globs.get("RETIRED_PATHS", ()))
    return frozenset(found), tuple(errs)


def extract_retired_paths_from_texts(
    policy_text: str | None,
    manifest_text: str | None,
) -> frozenset[str]:
    """Collects `RETIRED_PATHS` via pure AST from policies and manifest blobs."""
    paths, _ = extract_retired_paths_with_errors(policy_text, manifest_text)
    return paths


__all__ = [
    "extract_retired_paths_from_texts",
    "extract_retired_paths_with_errors",
    "find_by_norm",
    "is_non_test_python",
    "needs_blob_read",
]
