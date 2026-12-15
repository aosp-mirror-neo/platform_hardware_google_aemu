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
"""Pure zero-I/O monotonic comparators for `LayerImportPolicy` and set ratchets."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Set as AbstractSet
import sys
from typing import Any, Final

from core.architecture_types import LayerImportPolicy
from core.architecture_validators import policy_matches_file
from lib.formal.policy_ast_types import (
    RatchetViolation,
    is_production_python_path,
)

__PURE_ZERO_IO__: Final[bool] = True


def compare_non_expanding_set(
    name: str,
    pre: AbstractSet[str],
    post: AbstractSet[str],
    *,
    file_path: str,
    line: int,
    new_to_old: Mapping[str, str],
) -> list[RatchetViolation]:
    """Blocks new entries in `post - pre` unless transferred via `git mv`."""
    out: list[RatchetViolation] = []
    claimed: set[str] = set()
    for item in sorted(post - pre):
        old_item = new_to_old.get(item)
        if (old_item is not None and old_item in pre and
                old_item not in post and old_item not in claimed):
            claimed.add(old_item)
            continue
        out.append(
            RatchetViolation(
                "RATCHET_DEBT_SET_EXPANDED", file_path, line,
                f"`{name}` added `{item}` (debt/allowlist sets cannot expand).",
                f"Migrate `{item}` cleanly instead of expanding `{name}`."))
    return out


def _can_transfer_or_retire(
    item: str,
    is_glob: bool,
    post: AbstractSet[str],
    old_to_new: Mapping[str, str] | None,
    retired: AbstractSet[str],
    deleted_paths: AbstractSet[str] | None,
) -> bool:
    # A glob names no file, so a rename can never stand in for it.
    if is_glob:
        return False
    renamed = (old_to_new or {}).get(item)
    if renamed is not None and renamed in post:
        return True
    return (item in retired
            and (deleted_paths is None or item in deleted_paths))


def compare_non_shrinking_set(
    name: str,
    pre: AbstractSet[str],
    post: AbstractSet[str],
    *,
    file_path: str,
    line: int,
    code: str,
    old_to_new: Mapping[str, str] | None = None,
    retired: AbstractSet[str] = frozenset(),
    deleted_paths: AbstractSet[str] | None = None,
    allow_rename_or_retire: bool = False,
) -> list[RatchetViolation]:
    """Blocks removals from `pre - post` unless retired/deleted or renamed."""
    out: list[RatchetViolation] = []
    for item in sorted(pre - post):
        is_glob = any(ch in item for ch in "*?[")
        if allow_rename_or_retire and _can_transfer_or_retire(
                item, is_glob, post, old_to_new, retired, deleted_paths):
            continue
        fix = (f"Keep `{item}` in `{name}` (or delete the file and "
               "co-register it in `RETIRED_PATHS` / rename via `git mv`)."
               if allow_rename_or_retire and not is_glob else
               f"Keep `{item}` in `{name}`.")
        out.append(
            RatchetViolation(
                code, file_path, line,
                f"`{name}` dropped protected entry `{item}`.",
                fix))
    return out


def _is_top_level_blocked(policy: LayerImportPolicy, pkg: str) -> bool:
    """Returns True when `pkg` cannot pass top-level import checks for `policy`."""
    if any(pkg in mods for mods in policy.scoped_optional_top_level.values()):
        return False
    if pkg in policy.forbidden_top_level:
        return True
    if not policy.allowed_top_level or pkg in policy.allowed_top_level:
        return False
    return not (policy.allow_stdlib and pkg in sys.stdlib_module_names)


def _effective_scoped(
    policy: LayerImportPolicy,
    policy_map: Mapping[str, LayerImportPolicy],
) -> tuple[dict[str, set[str]], set[str], set[str]]:
    """Computes effective `(explicit_map, derived_pkgs, unresolved_parents)`."""
    explicit: dict[str, set[str]] = {
        pkg: set(prefs)
        for pkg, prefs in policy.scoped_dotted_allowlists.items()
    }
    derived: set[str] = set()
    if policy.derive_self_dotted_package:
        derived.add(policy.derive_self_dotted_package)
    unresolved: set[str] = set()
    for parent_id in policy.inherits_scoped_dotted_from:
        parent = policy_map.get(parent_id)
        if parent is None:
            unresolved.add(parent_id)
            continue
        for pkg, prefs in parent.scoped_dotted_allowlists.items():
            explicit.setdefault(pkg, set()).update(prefs)
        if parent.derive_self_dotted_package:
            derived.add(parent.derive_self_dotted_package)
    return explicit, derived, unresolved


def _compare_policy_paths(
    pre: LayerImportPolicy,
    post: LayerImportPolicy,
    *,
    file_path: str,
    line: int,
    old_to_new: Mapping[str, str],
    new_to_old: Mapping[str, str],
    deleted: AbstractSet[str],
    add: Callable[[str], None],
    out: list[RatchetViolation],
) -> None:
    pid = pre.policy_id
    for pref in sorted(set(pre.path_prefixes) - set(post.path_prefixes)):
        add(f"policy `{pid}` dropped `path_prefixes` entry `{pref}`.")
    for ep in sorted(pre.exact_paths - post.exact_paths):
        if ep in deleted:
            continue
        new_ep = old_to_new.get(ep)
        if (new_ep is not None and
                (not is_production_python_path(ep) or
                 is_production_python_path(new_ep)) and
                policy_matches_file(post, new_ep)):
            continue
        add(f"policy `{pid}` dropped surviving `exact_paths` entry `{ep}`.")
    for pref in sorted(
            set(post.excluded_prefixes) - set(pre.excluded_prefixes)):
        add(f"policy `{pid}` added `excluded_prefixes` entry `{pref}`.")
    out.extend(
        compare_non_expanding_set(
            f"LayerImportPolicy({pid}).excluded_exact_paths",
            pre.excluded_exact_paths, post.excluded_exact_paths,
            file_path=file_path, line=line, new_to_old=new_to_old))


def _resolve_pre_optional_mods(
    fpath: str,
    pre: LayerImportPolicy,
    post: LayerImportPolicy,
    new_to_old: Mapping[str, str],
    claimed: set[str],
) -> frozenset[str] | None:
    pre_mods = pre.scoped_optional_top_level.get(fpath)
    if pre_mods is not None:
        return pre_mods
    old_p = new_to_old.get(fpath)
    if (old_p is not None and old_p in pre.scoped_optional_top_level
            and old_p not in post.scoped_optional_top_level
            and old_p not in claimed):
        claimed.add(old_p)
        return pre.scoped_optional_top_level[old_p]
    return None


def _compare_policy_top_level(
    pre: LayerImportPolicy,
    post: LayerImportPolicy,
    new_to_old: Mapping[str, str],
    add: Callable[[str], None],
) -> None:
    pid = pre.policy_id
    if pre.allowed_top_level and not post.allowed_top_level:
        add(f"policy `{pid}` cleared `allowed_top_level` allowlist.")
    elif (pre.allowed_top_level
          and not post.allowed_top_level <= pre.allowed_top_level):
        extra = sorted(post.allowed_top_level - pre.allowed_top_level)
        add(f"policy `{pid}` widened `allowed_top_level` with {extra}.")
    for mod in sorted(pre.forbidden_top_level - post.forbidden_top_level):
        add(f"policy `{pid}` dropped `forbidden_top_level` entry `{mod}`.")
    if not pre.allow_stdlib and post.allow_stdlib:
        add(f"policy `{pid}` flipped `allow_stdlib` False -> True.")
    claimed: set[str] = set()
    for fpath, post_mods in sorted(post.scoped_optional_top_level.items()):
        pre_mods = _resolve_pre_optional_mods(
            fpath, pre, post, new_to_old, claimed)
        if pre_mods is None:
            add(f"policy `{pid}` added `scoped_optional_top_level` "
                f"`{fpath}` ({sorted(post_mods)}).")
            continue
        extra = sorted(post_mods - pre_mods)
        if extra:
            add(f"policy `{pid}` widened `scoped_optional_top_level"
                f"[{fpath!r}]` with {extra}.")


def _compare_policy_scoped_dotted(
    pre: LayerImportPolicy,
    post: LayerImportPolicy,
    pre_map: Mapping[str, LayerImportPolicy],
    post_map: Mapping[str, LayerImportPolicy],
    add: Callable[[str], None],
) -> None:
    """Enforces lattice monotonicity for `merged_scoped` dotted allowlists.

    In `core.architecture_validators.validate_layer_imports`, `top in
    merged_scoped` is a restriction guard (barring wildcards, bare `import top`,
    and non-allowlisted `top.*`). Thus adding a brand-new package key tightens
    the policy, while removing a previously guarded package unrestricts `top.*`
    unless `top` is blocked at top-level. Because `derive_self_dotted_package`
    both guards the owning row and injects dynamic prefixes into downstream
    `inherits_scoped_dotted_from` rows, changing or clearing it fails closed.
    """
    pid = pre.policy_id
    pre_exp, pre_drv, pre_unres = _effective_scoped(pre, pre_map)
    post_exp, post_drv, post_unres = _effective_scoped(post, post_map)
    pre_pkgs = set(pre_exp) | pre_drv
    post_pkgs = set(post_exp) | post_drv
    for pkg in sorted(pre_pkgs - post_pkgs):
        if not _is_top_level_blocked(post, pkg):
            add(f"policy `{pid}` dropped restricted package `{pkg}` from "
                "effective `scoped_dotted_allowlists` / `merged_scoped`.")
    for pkg in sorted(pre_pkgs & post_pkgs):
        extra = sorted(post_exp.get(pkg, set()) - pre_exp.get(pkg, set()))
        if extra:
            add(f"policy `{pid}` widened `scoped_dotted_allowlists[{pkg!r}]` "
                f"with {extra}.")
    for inh in sorted(
            set(post.inherits_scoped_dotted_from) -
            set(pre.inherits_scoped_dotted_from)):
        add(f"policy `{pid}` added `inherits_scoped_dotted_from` `{inh}`.")
    for inh in sorted(pre_unres - post_unres):
        add(f"policy `{pid}` dropped unresolved `inherits_scoped_dotted_from` "
            f"`{inh}`.")
    if post.derive_self_dotted_package != pre.derive_self_dotted_package:
        add(f"policy `{pid}` changed `derive_self_dotted_package` from "
            f"{pre.derive_self_dotted_package!r} to "
            f"{post.derive_self_dotted_package!r} (impacts owning row and "
            "downstream `inherits_scoped_dotted_from` rows).")
    for bad in sorted(
            pre.forbidden_dotted_prefixes - post.forbidden_dotted_prefixes):
        add(f"policy `{pid}` dropped `forbidden_dotted_prefixes` `{bad}`.")


def _compare_policy_min_files(
    pre: LayerImportPolicy,
    post: LayerImportPolicy,
    deleted: AbstractSet[str],
    add: Callable[[str], None],
) -> None:
    pid = pre.policy_id
    if not pre.allow_empty_until_present and post.allow_empty_until_present:
        add(f"policy `{pid}` flipped `allow_empty_until_present` False->True.")
    if post.min_matched_files < 0:
        add(f"policy `{pid}` set negative `min_matched_files` "
            f"({post.min_matched_files}).")
        return
    if pre.min_matched_files > 0:
        # Credit only deleted production Python modules actually governed by
        # `validate_layer_imports` (never `.md`, `.js`, or test files).
        del_cnt = sum(
            1 for p in deleted
            if is_production_python_path(p) and policy_matches_file(pre, p))
        min_floor = max(0 if post.allow_empty_until_present else 1,
                        pre.min_matched_files - del_cnt)
        if post.min_matched_files < min_floor:
            add(f"policy `{pid}` lowered `min_matched_files` from "
                f"{pre.min_matched_files} to {post.min_matched_files} "
                f"(floor {min_floor}).")


def _compare_policy_pair(
    pre: LayerImportPolicy,
    post: LayerImportPolicy,
    *,
    pre_map: Mapping[str, LayerImportPolicy],
    post_map: Mapping[str, LayerImportPolicy],
    file_path: str,
    line: int,
    old_to_new: Mapping[str, str],
    new_to_old: Mapping[str, str],
    deleted: AbstractSet[str],
) -> list[RatchetViolation]:
    out: list[RatchetViolation] = []
    fix = f"Keep `LayerImportPolicy(policy_id={pre.policy_id!r})` <= pre-image."

    def _add(msg: str) -> None:
        out.append(
            RatchetViolation("RATCHET_POLICY_WEAKENED", file_path, line, msg,
                             fix))

    _compare_policy_paths(
        pre, post, file_path=file_path, line=line, old_to_new=old_to_new,
        new_to_old=new_to_old, deleted=deleted, add=_add, out=out)
    _compare_policy_top_level(pre, post, new_to_old, _add)
    _compare_policy_scoped_dotted(pre, post, pre_map, post_map, _add)
    _compare_policy_min_files(pre, post, deleted, _add)
    return out


def _index_policies(
    raw: Any,
    file_path: str,
    line: int,
    label: str,
    violations: list[RatchetViolation],
) -> dict[str, LayerImportPolicy] | None:
    if not isinstance(raw, tuple) or any(
            not isinstance(x, LayerImportPolicy) for x in raw):
        violations.append(
            RatchetViolation(
                "RATCHET_POLICY_TYPE_ERROR", file_path, line,
                f"`LAYER_IMPORT_POLICIES` ({label}) must be a tuple of "
                "`LayerImportPolicy` literals.",
                "Declare every row using literal `LayerImportPolicy(...)` calls."
            ))
        return None
    indexed: dict[str, LayerImportPolicy] = {}
    for pol in raw:
        bad_id = not isinstance(pol.policy_id, str)
        bad_min = (isinstance(pol.min_matched_files, bool) or
                   not isinstance(pol.min_matched_files, int))
        bad_drv = not isinstance(pol.derive_self_dotted_package, str)
        if bad_id or bad_min or bad_drv:
            violations.append(
                RatchetViolation(
                    "RATCHET_POLICY_TYPE_ERROR", file_path, line,
                    f"`LAYER_IMPORT_POLICIES` ({label}) contains invalid field "
                    f"types in row {pol.policy_id!r}.",
                    "Use `str` ids/prefixes and non-bool `int` counts."))
            return None
        if pol.policy_id in indexed:
            violations.append(
                RatchetViolation(
                    "RATCHET_POLICY_DUPLICATE_ID", file_path, line,
                    f"Duplicate `policy_id` `{pol.policy_id}` in {label}.",
                    "Ensure every `LayerImportPolicy` has a unique `policy_id`."
                ))
            return None
        indexed[pol.policy_id] = pol
    return indexed


def compare_layer_import_policies(
    pre_raw: Any,
    post_raw: Any,
    *,
    file_path: str,
    line: int,
    pre_line: int | None = None,
    old_to_new: Mapping[str, str],
    new_to_old: Mapping[str, str],
    deleted: AbstractSet[str],
) -> list[RatchetViolation]:
    """Checks partial order `PolicySpec_post <= PolicySpec_pre` by `policy_id`."""
    violations: list[RatchetViolation] = []
    pre_p = _index_policies(
        pre_raw, file_path, line if pre_line is None else pre_line,
        "pre-image", violations)
    post_p = _index_policies(post_raw, file_path, line, "post-image",
                             violations)
    if pre_p is None or post_p is None:
        return violations
    for pid in sorted(pre_p):
        if pid not in post_p:
            violations.append(
                RatchetViolation(
                    "RATCHET_POLICY_ROW_DROPPED", file_path, line,
                    f"`LAYER_IMPORT_POLICIES` dropped row `policy_id={pid!r}`.",
                    f"Restore the `{pid}` `LayerImportPolicy` row."))
            continue
        violations.extend(
            _compare_policy_pair(
                pre_p[pid], post_p[pid], pre_map=pre_p, post_map=post_p,
                file_path=file_path, line=line, old_to_new=old_to_new,
                new_to_old=new_to_old, deleted=deleted))
    return violations


__all__ = [
    "compare_layer_import_policies",
    "compare_non_expanding_set",
    "compare_non_shrinking_set",
]
