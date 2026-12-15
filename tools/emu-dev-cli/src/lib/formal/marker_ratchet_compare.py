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
"""Pure zero-I/O comparators for `manifest.py` globs and module markers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence, Set as AbstractSet
from typing import Final

from core.architecture_types import ModulePolicyMarkers
from lib.formal.layer_policy_compare import compare_non_shrinking_set
from lib.formal.policy_ast_eval import (
    MarkerExtractionResult,
    extract_manifest_globs,
    extract_module_ratchet_markers,
)
from lib.formal.policy_ast_types import (
    ARCH_POLICIES_REL_PATH,
    BUILD_BAZEL_REL_PATH,
    MANIFEST_GLOB_KEYS,
    MANIFEST_REL_PATH,
    PolicyEvalError,
    RatchetDiffSnapshot,
    RatchetViolation,
    invert_renames,
    is_production_python_path,
    normalize_posix_rel_path,
    normalize_tool_rel_path,
    strip_tool_mount_prefix,
)

__PURE_ZERO_IO__: Final[bool] = True

_PROTECTED_ROOT_PATHS: Final[frozenset[str]] = frozenset({
    ARCH_POLICIES_REL_PATH,
    MANIFEST_REL_PATH,
    BUILD_BAZEL_REL_PATH,
})


def _is_active_guard_test_path(norm_path: str) -> bool:
    """Mirrors `BUILD.bazel` `TEST_GLOB_PATTERNS`, `PY_TEST_EXCLUDES`, `all_tests`."""
    norm = normalize_posix_rel_path(norm_path)
    if not norm or ".." in norm.split("/"):
        return False
    if not norm.startswith("tests/") or norm.startswith("tests/testlib/"):
        return False
    if "benchmark" in norm or not norm.endswith(".py"):
        return False
    fname = norm.rsplit("/", 1)[-1]
    return fname.endswith("_test.py") or fname.startswith("test_")


def _allowed_manifest_renames(
    key: str,
    old_to_new: Mapping[str, str],
) -> Mapping[str, str]:
    if key == "BASE_GATE_CLOSURE_ENTRYPOINTS":
        return {
            old: new for old, new in old_to_new.items()
            if is_production_python_path(new)
        }
    if key == "PROTECTED_GUARD_TEST_GLOBS":
        return {
            old: new for old, new in old_to_new.items()
            if _is_active_guard_test_path(new)
        }
    return old_to_new


def _manifest_parse_violations(
    errors: Sequence[PolicyEvalError],
    file_path: str,
    *,
    side: str | None = None,
) -> list[RatchetViolation]:
    return [
        RatchetViolation(
            "RATCHET_MANIFEST_PARSE_ERROR", file_path, err.lineno,
            f"Unreadable manifest constant `{err.binding}` in {err.path}: "
            f"{err.message}.",
            "Keep `manifest.py` constants as pure literal AST expressions.",
            side=side,
        ) for err in errors
    ]


def compare_manifest_ast(
    pre_text: str,
    post_text: str,
    *,
    file_path: str = "src/lib/formal/manifest.py",
    renamed_paths: Mapping[str, str] | None = None,
    retired_paths_override: AbstractSet[str] = frozenset(),
    deleted_paths: AbstractSet[str] = frozenset(),
    mount_prefix: str | None = None,
) -> tuple[RatchetViolation, ...]:
    """Pure AST monotonic comparison for `src/lib/formal/manifest.py` blobs."""
    pre_m = extract_manifest_globs(pre_text, filename=f"pre:{file_path}")
    post_m = extract_manifest_globs(post_text, filename=file_path)
    out = (
        _manifest_parse_violations(pre_m.errors, file_path, side="PARENT")
        + _manifest_parse_violations(post_m.errors, file_path))
    if out:
        return tuple(out)
    old_to_new, _ = invert_renames(renamed_paths, mount_prefix=mount_prefix)
    post_retired = post_m.globs.get("RETIRED_PATHS", frozenset()) | _norm_paths(
        retired_paths_override)
    del_norm = frozenset(
        norm for p in deleted_paths
        if (norm := (normalize_tool_rel_path(p) if mount_prefix is None else
                     strip_tool_mount_prefix(p, mount_prefix))))
    for key in MANIFEST_GLOB_KEYS:
        if key not in pre_m.globs:
            continue
        if key not in post_m.globs:
            out.append(
                RatchetViolation(
                    "RATCHET_MANIFEST_KEY_DROPPED",
                    file_path,
                    pre_m.lines.get(key, 1),
                    f"`{file_path}` dropped protected constant `{key}`.",
                    f"Restore `{key}` inside `{file_path}`.",
                    side="PARENT",
                ))
            continue
        ln = post_m.lines.get(key, pre_m.lines.get(key, 1))
        out.extend(
            compare_non_shrinking_set(
                key,
                pre_m.globs[key],
                post_m.globs[key],
                file_path=file_path,
                line=ln,
                code="RATCHET_MANIFEST_SHRUNK",
                old_to_new=_allowed_manifest_renames(key, old_to_new),
                retired=post_retired,
                deleted_paths=del_norm if key != "RETIRED_PATHS" else None,
                allow_rename_or_retire=(key != "RETIRED_PATHS"),
            ))
    return tuple(out)


def _norm_paths(paths: AbstractSet[str]) -> frozenset[str]:
    return frozenset(normalize_tool_rel_path(p) for p in paths)


def _marker_parse_violations(
    errors: Sequence[PolicyEvalError], file_path: str, *, side: str | None = None,
) -> list[RatchetViolation]:
    scope = f"parent `{file_path}`" if side == "PARENT" else f"`{file_path}`"
    return [
        RatchetViolation(
            "RATCHET_MARKER_PARSE_ERROR", file_path, err.lineno,
            f"Unreadable marker `{err.binding}` in {scope}: {err.message}.",
            "Declare module markers as plain top-level literals.", side=side,
        ) for err in errors
    ]


def _active_marker_labels(markers: ModulePolicyMarkers) -> list[str]:
    return [
        lbl for cond, lbl in (
            (markers.pure_zero_io, "__PURE_ZERO_IO__"),
            (markers.gate_closure_entrypoint, "__GATE_CLOSURE_ENTRYPOINT__"),
            (bool(markers.forbidden_dotted_imports),
             "__FORBIDDEN_DOTTED_IMPORTS__"),
        ) if cond
    ]


def _check_deleted_module_markers(
    pre_path: str,
    norm_pre: str,
    pre_m: ModulePolicyMarkers,
    retired_paths: AbstractSet[str],
    out: list[RatchetViolation],
) -> None:
    if norm_pre in _norm_paths(retired_paths):
        return
    active = _active_marker_labels(pre_m)
    if active:
        out.append(
            RatchetViolation(
                "RATCHET_PROTECTED_MODULE_DELETED",
                pre_path,
                1,
                f"Deleted marker-protected module `{pre_path}` "
                f"({', '.join(active)}) without rename or `RETIRED_PATHS`.",
                f"Rename via `git mv` preserving markers, or register "
                f"`{norm_pre}` in `RETIRED_PATHS`.",
                side="PARENT",
            ))


def _marker_violation_loc(
    name: str,
    pre_path: str,
    target: str,
    pre_res: MarkerExtractionResult,
    post_res: MarkerExtractionResult,
) -> tuple[str, int, str | None]:
    post_ln = post_res.lines.get(name)
    if post_ln is not None:
        return target, post_ln, None
    return pre_path, pre_res.lines.get(name, 1), "PARENT"


def _check_modified_module_markers(
    pre_path: str,
    target: str,
    pre_res: MarkerExtractionResult,
    post_res: MarkerExtractionResult,
    out: list[RatchetViolation],
) -> None:
    pre_m, post_m = pre_res.markers, post_res.markers
    for attr, name in (
        ("pure_zero_io", "__PURE_ZERO_IO__"),
        ("gate_closure_entrypoint", "__GATE_CLOSURE_ENTRYPOINT__"),
    ):
        if getattr(pre_m, attr) and not getattr(post_m, attr):
            v_path, ln, side = _marker_violation_loc(
                name, pre_path, target, pre_res, post_res)
            out.append(
                RatchetViolation(
                    "RATCHET_MARKER_WEAKENED",
                    v_path,
                    ln,
                    f"`{target}` removed or flipped `{name} = True`.",
                    f"Restore `{name}: Final[bool] = True`.",
                    side=side,
                ))
    missing = sorted(
        set(pre_m.forbidden_dotted_imports) -
        set(post_m.forbidden_dotted_imports))
    if missing:
        v_path, ln, side = _marker_violation_loc(
            "__FORBIDDEN_DOTTED_IMPORTS__", pre_path, target, pre_res, post_res)
        out.append(
            RatchetViolation(
                "RATCHET_MARKER_WEAKENED",
                v_path,
                ln,
                f"`{target}` dropped `__FORBIDDEN_DOTTED_IMPORTS__` entries "
                f"{missing}.",
                "Retain all pre-existing entries in "
                "`__FORBIDDEN_DOTTED_IMPORTS__`.",
                side=side,
            ))


def compare_module_markers(
    pre_text: str,
    post_text: str | None,
    *,
    pre_path: str,
    post_path: str | None = None,
    is_deleted: bool = False,
    retired_paths: AbstractSet[str] = frozenset(),
) -> tuple[RatchetViolation, ...]:
    """Verifies per-module ratchet markers never weaken across edits/moves."""
    norm_pre = normalize_tool_rel_path(pre_path)
    target = post_path or pre_path
    pre_res = extract_module_ratchet_markers(
        pre_text, filename=f"pre:{pre_path}")
    out = _marker_parse_violations(pre_res.errors, pre_path, side="PARENT")
    if is_deleted or post_text is None:
        _check_deleted_module_markers(
            pre_path, norm_pre, pre_res.markers, retired_paths, out)
        return tuple(out)
    post_res = extract_module_ratchet_markers(post_text, filename=target)
    if post_res.errors:
        out.extend(_marker_parse_violations(post_res.errors, target))
        return tuple(out)
    _check_modified_module_markers(pre_path, target, pre_res, post_res, out)
    return tuple(out)


def _check_boundary_rename(
    raw_p: str,
    norm_p: str,
    raw_dst: str,
    mount_prefix: str,
    matches: Callable[[str], bool],
) -> RatchetViolation | None:
    is_root = norm_p in _PROTECTED_ROOT_PATHS
    in_bounds = matches(norm_p)
    if not is_root and not in_bounds:
        return None
    dst_norm = strip_tool_mount_prefix(raw_dst, mount_prefix)
    if dst_norm is None:
        return RatchetViolation(
            "RATCHET_BOUNDARY_ESCAPE", raw_dst, 1,
            f"Cross-mount rename `{raw_p}` -> `{raw_dst}` left "
            f"the tool prefix `{mount_prefix}`.",
            "Keep protected modules inside the active tool root.")
    if is_root:
        return RatchetViolation(
            "RATCHET_BOUNDARY_ESCAPE", raw_dst, 1,
            f"Renamed protected root file `{raw_p}` -> `{raw_dst}`; "
            "canonical policy/manifest/BUILD paths cannot be moved.",
            f"Keep `{norm_p}` at its canonical path.")
    if not matches(dst_norm):
        return RatchetViolation(
            "RATCHET_BOUNDARY_ESCAPE", raw_dst, 1,
            f"Renamed protected file `{raw_p}` -> `{raw_dst}` "
            "outside `VERIFIER_SELF_MODIFICATION_GLOBS`.",
            "Keep the renamed module inside a protected boundary "
            "glob or expand the glob monotonically.")
    if is_production_python_path(norm_p) and not is_production_python_path(dst_norm):
        return RatchetViolation(
            "RATCHET_BOUNDARY_ESCAPE", raw_dst, 1,
            f"Renamed protected production module `{raw_p}` -> "
            f"`{raw_dst}` to a non-production/test path.",
            "Keep production modules as non-test `.py` files "
            "inside the protected boundary.")
    return None


def check_boundary_deletions(
    snapshot: RatchetDiffSnapshot,
    boundary_globs: AbstractSet[str],
    mount_prefix: str,
    retired: AbstractSet[str],
    glob_matcher: Callable[[str, str], bool],
) -> tuple[list[RatchetViolation], frozenset[str]]:
    """Checks deleted or renamed protected-boundary files without escape.

    Returns `(violations, emitted_escape_norms)` so the module-marker
    pass skips emitting a duplicate `RATCHET_BOUNDARY_ESCAPE` on the same path.
    """
    out: list[RatchetViolation] = []
    emitted_escapes: set[str] = set()
    retired_norm = _norm_paths(retired)

    def _matches(norm: str) -> bool:
        return any(glob_matcher(norm, g) for g in boundary_globs)

    for raw_p in sorted(snapshot.deleted_paths | set(snapshot.renamed_paths)):
        norm_p = strip_tool_mount_prefix(raw_p, mount_prefix)
        if norm_p is None:
            continue
        is_renamed = raw_p in snapshot.renamed_paths
        hit = (
            _check_boundary_rename(
                raw_p, norm_p, snapshot.renamed_paths[raw_p], mount_prefix,
                _matches) if is_renamed else None)
        if hit is not None:
            emitted_escapes.add(norm_p)
            out.append(hit)
            continue
        if (not is_renamed and norm_p not in _PROTECTED_ROOT_PATHS
                and _matches(norm_p) and norm_p not in retired_norm):
            out.append(
                RatchetViolation(
                    "RATCHET_PROTECTED_FILE_DELETED",
                    raw_p,
                    1,
                    f"Deleted protected file `{raw_p}` without `git mv` "
                    "rename or co-registration in `RETIRED_PATHS`.",
                    f"Rename via `git mv` or add `{norm_p}` to "
                    "`RETIRED_PATHS`.",
                    side="PARENT",
                ))
    return out, frozenset(emitted_escapes)


def _check_renamed_module_markers(
    snapshot: RatchetDiffSnapshot, pre_raw: str, norm_p: str, pre_text: str,
    raw_dst: str, post_norm_map: Mapping[str, str], retired_norm: AbstractSet[str],
    mount_prefix: str, emitted_escapes: AbstractSet[str],
    out: list[RatchetViolation],
) -> None:
    new_norm = strip_tool_mount_prefix(raw_dst, mount_prefix)
    if new_norm is None:
        post_text = snapshot.post_texts.get(raw_dst)
        out.extend(
            compare_module_markers(
                pre_text, post_text, pre_path=pre_raw, post_path=raw_dst,
                is_deleted=(post_text is None), retired_paths=retired_norm))
        if norm_p not in emitted_escapes:
            out.append(
                RatchetViolation(
                    "RATCHET_BOUNDARY_ESCAPE", raw_dst, 1,
                    f"Cross-mount rename `{pre_raw}` -> `{raw_dst}` "
                    f"left the tool prefix `{mount_prefix}`.",
                    "Keep `emu-dev-cli` modules inside the active tool "
                    "root so architecture ratchets stay attached."))
        return
    post_raw = post_norm_map.get(new_norm)
    post_text = (snapshot.post_texts.get(post_raw)
                 if post_raw is not None else None)
    target_path = post_raw or raw_dst
    # Retired modules moved to test/non-production paths may drop production markers.
    if norm_p in retired_norm and not is_production_python_path(new_norm):
        return
    out.extend(
        compare_module_markers(
            pre_text, post_text, pre_path=pre_raw, post_path=target_path,
            is_deleted=(post_text is None), retired_paths=retired_norm))
    if is_production_python_path(new_norm) or norm_p in emitted_escapes:
        return
    pre_res = extract_module_ratchet_markers(
        pre_text, filename=f"pre:{pre_raw}")
    if pre_res.errors or _active_marker_labels(pre_res.markers):
        out.append(
            RatchetViolation(
                "RATCHET_BOUNDARY_ESCAPE", target_path, 1,
                f"Renamed marker-protected module `{pre_raw}` -> "
                f"`{target_path}` to a non-production/test path.",
                f"Keep `{pre_raw}` as a production `.py` module, or "
                f"register `{norm_p}` in `RETIRED_PATHS`."))


def _check_single_module_markers(
    snapshot: RatchetDiffSnapshot, pre_raw: str, norm_p: str,
    post_norm_map: Mapping[str, str], renamed_raw_by_norm: Mapping[str, str],
    deleted_norm: AbstractSet[str], retired_norm: AbstractSet[str],
    mount_prefix: str, emitted_escapes: AbstractSet[str],
    out: list[RatchetViolation],
) -> None:
    pre_text = snapshot.pre_texts[pre_raw]
    if norm_p in renamed_raw_by_norm:
        _check_renamed_module_markers(
            snapshot, pre_raw, norm_p, pre_text, renamed_raw_by_norm[norm_p],
            post_norm_map, retired_norm, mount_prefix, emitted_escapes, out)
        return
    if norm_p in deleted_norm or norm_p not in post_norm_map:
        if norm_p not in (ARCH_POLICIES_REL_PATH, MANIFEST_REL_PATH):
            out.extend(
                compare_module_markers(
                    pre_text, None, pre_path=pre_raw, is_deleted=True,
                    retired_paths=retired_norm))
        return
    post_raw = post_norm_map[norm_p]
    post_text = snapshot.post_texts[post_raw]
    if pre_text != post_text:
        out.extend(
            compare_module_markers(
                pre_text, post_text, pre_path=pre_raw, post_path=post_raw,
                retired_paths=retired_norm))


def check_python_module_markers(
    snapshot: RatchetDiffSnapshot, post_norm_map: Mapping[str, str],
    renamed_raw_by_norm: Mapping[str, str], deleted_norm: AbstractSet[str],
    retired: AbstractSet[str], mount_prefix: str,
    emitted_escapes: AbstractSet[str], out: list[RatchetViolation],
) -> None:
    """Checks ratchet markers across modified, renamed, and deleted `.py` files."""
    retired_norm = _norm_paths(retired)
    for pre_raw in sorted(snapshot.pre_texts):
        norm_p = strip_tool_mount_prefix(pre_raw, mount_prefix)
        if norm_p is None or not is_production_python_path(norm_p):
            continue
        _check_single_module_markers(
            snapshot, pre_raw, norm_p, post_norm_map, renamed_raw_by_norm,
            deleted_norm, retired_norm, mount_prefix, emitted_escapes, out)


__all__ = [
    "check_boundary_deletions",
    "check_python_module_markers",
    "compare_manifest_ast",
    "compare_module_markers",
]
