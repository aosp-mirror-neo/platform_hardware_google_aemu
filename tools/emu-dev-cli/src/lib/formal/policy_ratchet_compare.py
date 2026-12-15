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
"""Pure zero-I/O monotonic comparator for `src/core/architecture_policies.py`."""

from __future__ import annotations

from collections.abc import Mapping, Set as AbstractSet
from dataclasses import replace
from typing import Any, Final

from lib.formal.layer_policy_compare import (
    compare_layer_import_policies,
    compare_non_expanding_set,
    compare_non_shrinking_set,
)
from lib.formal.policy_ast_eval import extract_policy_bindings
from lib.formal.policy_ast_types import (
    ARCH_POLICIES_REL_PATH,
    ARCH_POLICY_TARGET_NAMES,
    AstEvalResult,
    CEILING_MAP_NAMES,
    NON_EXPANDING_PATH_SET_NAMES,
    RatchetViolation,
    invert_renames,
    normalize_tool_rel_path,
    strip_tool_mount_prefix,
)

__PURE_ZERO_IO__: Final[bool] = True

_CAP_KEY: Final[str] = "AUTHORIZED_ADAPTER_CEILING_CAPS"
_LOC_KEY: Final[str] = "OVERSIZED_LEGACY_FILE_MAX_LOC"


def _as_int_map(
    raw: Any,
    name: str,
    file_path: str,
    line: int,
    label: str,
    violations: list[RatchetViolation],
    *,
    side: str | None = None,
) -> dict[str, int] | None:
    if not isinstance(raw, Mapping):
        violations.append(
            RatchetViolation(
                "RATCHET_POLICY_TYPE_ERROR", file_path, line,
                f"`{name}` ({label}) must be a mapping of str->int, "
                f"got {type(raw).__name__}.",
                f"Restore `{name}` as a literal `MappingProxyType({{...}})`.",
                side=side))
        return None
    out: dict[str, int] = {}
    for k, v in raw.items():
        if (not isinstance(k, str) or isinstance(v, bool)
                or not isinstance(v, int) or v < 0):
            violations.append(
                RatchetViolation(
                    "RATCHET_POLICY_TYPE_ERROR", file_path, line,
                    f"`{name}` ({label}) entry {k!r}: {v!r} must be "
                    "`(str, int >= 0)`.",
                    "Use literal string keys and non-negative integer ceilings.",
                    side=side))
            return None
        out[k] = v
    return out


def _as_str_set(
    raw: Any,
    name: str,
    file_path: str,
    line: int,
    label: str,
    violations: list[RatchetViolation],
    *,
    side: str | None = None,
) -> frozenset[str] | None:
    if not isinstance(raw, (frozenset, tuple)):
        violations.append(
            RatchetViolation(
                "RATCHET_POLICY_TYPE_ERROR", file_path, line,
                f"`{name}` ({label}) must be a literal set/sequence of str, "
                f"got {type(raw).__name__}.",
                f"Restore `{name}` as a literal `frozenset({{...}})`.",
                side=side))
        return None
    for item in raw:
        if not isinstance(item, str):
            violations.append(
                RatchetViolation(
                    "RATCHET_POLICY_TYPE_ERROR", file_path, line,
                    f"`{name}` ({label}) item {item!r} must be str, "
                    f"got {type(item).__name__}.",
                    f"Use literal string entries in `{name}`.",
                    side=side))
            return None
    return frozenset(raw)


def _claim_and_check_ceiling_entry(
    name: str,
    key: str,
    pre: Mapping[str, int],
    post: Mapping[str, int],
    new_to_old: Mapping[str, str],
    claimed_old: set[str],
    *,
    file_path: str,
    line: int,
) -> RatchetViolation | None:
    val = post[key]
    if key in pre:
        if val <= pre[key]:
            return None
        return RatchetViolation(
            "RATCHET_CEILING_INCREASED", file_path, line,
            f"`{name}[{key!r}]` increased from {pre[key]} to {val}.",
            f"Keep `{key}` at or below {pre[key]}.")
    old_key = new_to_old.get(key)
    if (old_key is None or old_key not in pre or old_key in post
            or old_key in claimed_old):
        return RatchetViolation(
            "RATCHET_CEILING_ENTRY_ADDED", file_path, line,
            f"`{name}` added `{key}` ({val}) without a 1-to-1 "
            "`git mv` rename removing its old key.",
            f"Remove `{key}` from `{name}` instead of adding debt.")
    claimed_old.add(old_key)
    if val <= pre[old_key]:
        return None
    return RatchetViolation(
        "RATCHET_CEILING_INCREASED", file_path, line,
        f"`{name}` rename `{old_key}` -> `{key}` raised "
        f"ceiling from {pre[old_key]} to {val}.",
        f"Set `{key}` to <= {pre[old_key]}.")


def _compare_non_increasing_map(
    name: str,
    pre: Mapping[str, int],
    post: Mapping[str, int],
    *,
    file_path: str,
    line: int,
    new_to_old: Mapping[str, str],
    require_existing_keys: bool = False,
    check_sum: bool = True,
) -> list[RatchetViolation]:
    out: list[RatchetViolation] = []
    if check_sum and sum(post.values()) > sum(pre.values()):
        out.append(
            RatchetViolation(
                "RATCHET_CEILING_SUM_INCREASED", file_path, line,
                f"`{name}` aggregate sum increased from {sum(pre.values())} "
                f"to {sum(post.values())}.",
                f"Keep `{name}` aggregate total monotonically non-increasing."))
    claimed_old: set[str] = set()
    for key in sorted(post):
        violation = _claim_and_check_ceiling_entry(
            name, key, pre, post, new_to_old, claimed_old,
            file_path=file_path, line=line)
        if violation is not None:
            out.append(violation)
    if not require_existing_keys:
        return out
    for old_k in sorted(pre):
        if old_k not in post and old_k not in claimed_old:
            out.append(
                RatchetViolation(
                    "RATCHET_CAP_KEY_DROPPED", file_path, line,
                    f"`{name}` dropped cap entry `{old_k}` ({pre[old_k]}).",
                    f"Retain `{old_k}` in `{name}` at <= {pre[old_k]}."))
    return out


def _compare_adapter_caps(
    pre_res: AstEvalResult,
    post_res: AstEvalResult,
    file_path: str,
    out: list[RatchetViolation],
) -> dict[str, int] | None:
    if _CAP_KEY not in pre_res.values or _CAP_KEY not in post_res.values:
        return None
    pre_ln = pre_res.lines.get(_CAP_KEY, 1)
    post_ln = post_res.lines.get(_CAP_KEY, 1)
    pre_c = _as_int_map(
        pre_res.values[_CAP_KEY], _CAP_KEY, file_path, pre_ln, "pre-image",
        out, side="PARENT")
    post_c = _as_int_map(
        post_res.values[_CAP_KEY], _CAP_KEY, file_path, post_ln, "post-image",
        out)
    if pre_c is None or post_c is None:
        return None
    # `AUTHORIZED_ADAPTER_CEILING_CAPS` keys are symbolic policy map names,
    # never file paths, so `git mv` renames must not transfer/swap them.
    out.extend(
        _compare_non_increasing_map(
            _CAP_KEY, pre_c, post_c, file_path=file_path, line=post_ln,
            new_to_old={}, require_existing_keys=True, check_sum=True))
    return post_c


def _compare_ceilings_and_loc(
    pre_res: AstEvalResult,
    post_res: AstEvalResult,
    file_path: str,
    new_to_old: Mapping[str, str],
    post_caps: Mapping[str, int] | None,
    out: list[RatchetViolation],
) -> None:
    for name in CEILING_MAP_NAMES:
        if name not in pre_res.values or name not in post_res.values:
            continue
        pre_ln = pre_res.lines.get(name, 1)
        post_ln = post_res.lines.get(name, 1)
        pre_m = _as_int_map(
            pre_res.values[name], name, file_path, pre_ln, "pre-image", out,
            side="PARENT")
        post_m = _as_int_map(
            post_res.values[name], name, file_path, post_ln, "post-image", out)
        if pre_m is None or post_m is None:
            continue
        out.extend(
            _compare_non_increasing_map(
                name, pre_m, post_m, file_path=file_path, line=post_ln,
                new_to_old=new_to_old, check_sum=True))
        if post_caps is None or name not in post_caps:
            continue
        total = sum(post_m.values())
        if total > post_caps[name]:
            out.append(
                RatchetViolation(
                    "RATCHET_CEILING_SUM_EXCEEDS_CAP", file_path, post_ln,
                    f"`{name}` sum ({total}) exceeds "
                    f"`{_CAP_KEY}[{name!r}]` ({post_caps[name]}).",
                    f"Lower `{name}` entries so total sum <= "
                    f"{post_caps[name]}."))
    if _LOC_KEY in pre_res.values and _LOC_KEY in post_res.values:
        pre_ln = pre_res.lines.get(_LOC_KEY, 1)
        post_ln = post_res.lines.get(_LOC_KEY, 1)
        pre_loc = _as_int_map(
            pre_res.values[_LOC_KEY], _LOC_KEY, file_path, pre_ln, "pre-image",
            out, side="PARENT")
        post_loc = _as_int_map(
            post_res.values[_LOC_KEY], _LOC_KEY, file_path, post_ln,
            "post-image", out)
        if pre_loc is not None and post_loc is not None:
            out.extend(
                _compare_non_increasing_map(
                    _LOC_KEY, pre_loc, post_loc, file_path=file_path,
                    line=post_ln, new_to_old=new_to_old, check_sum=False))


def _compare_path_sets(
    pre_res: AstEvalResult,
    post_res: AstEvalResult,
    file_path: str,
    new_to_old: Mapping[str, str],
    out: list[RatchetViolation],
) -> None:
    for name in NON_EXPANDING_PATH_SET_NAMES:
        if name not in pre_res.values or name not in post_res.values:
            continue
        pre_ln = pre_res.lines.get(name, 1)
        post_ln = post_res.lines.get(name, 1)
        pre_s = _as_str_set(
            pre_res.values[name], name, file_path, pre_ln, "pre-image", out,
            side="PARENT")
        post_s = _as_str_set(
            post_res.values[name], name, file_path, post_ln, "post-image", out)
        if pre_s is not None and post_s is not None:
            out.extend(
                compare_non_expanding_set(
                    name, pre_s, post_s, file_path=file_path, line=post_ln,
                    new_to_old=new_to_old))
    if "RETIRED_PATHS" in pre_res.values and "RETIRED_PATHS" in post_res.values:
        pre_ln = pre_res.lines.get("RETIRED_PATHS", 1)
        post_ln = post_res.lines.get("RETIRED_PATHS", 1)
        pre_r = _as_str_set(
            pre_res.values["RETIRED_PATHS"], "RETIRED_PATHS", file_path,
            pre_ln, "pre-image", out, side="PARENT")
        post_r = _as_str_set(
            post_res.values["RETIRED_PATHS"], "RETIRED_PATHS", file_path,
            post_ln, "post-image", out)
        if pre_r is not None and post_r is not None:
            out.extend(
                compare_non_shrinking_set(
                    "RETIRED_PATHS", pre_r, post_r, file_path=file_path,
                    line=post_ln, code="RATCHET_RETIRED_PATH_REMOVED"))


def compare_architecture_policies(
    pre_text: str,
    post_text: str,
    *,
    file_path: str = ARCH_POLICIES_REL_PATH,
    renamed_paths: Mapping[str, str] | None = None,
    deleted_paths: AbstractSet[str] = frozenset(),
    mount_prefix: str | None = None,
) -> tuple[RatchetViolation, ...]:
    """Compares pre- vs post-image `architecture_policies.py` AST literals.

    Args:
        pre_text: Full source text of the parent (`pre-image`) policy file.
        post_text: Full source text of the candidate (`post-image`) policy file.
        file_path: Repository-relative path recorded on emitted violations.
        renamed_paths: Raw repository `old_path -> new_path` renames read under
            `mount_prefix` for 1-to-1 ceiling/set key transfer.
        deleted_paths: Raw repository deleted paths read under `mount_prefix`.
        mount_prefix: Active `emu-dev-cli` mount prefix (or `None` to infer).

    Returns:
        Tuple of blocking `RatchetViolation` items. Returns only parse errors
        (and skips monotonic comparisons) when either image fails strict AST
        parsing; returns `()` when no ratchet regressions are found.
    """
    pre_res = extract_policy_bindings(
        pre_text, filename=f"pre:{file_path}",
        target_names=ARCH_POLICY_TARGET_NAMES, strict_statements=True)
    post_res = extract_policy_bindings(
        post_text, filename=file_path,
        target_names=ARCH_POLICY_TARGET_NAMES, strict_statements=True)
    out: list[RatchetViolation] = [
        RatchetViolation(
            "RATCHET_POLICY_PARSE_ERROR", file_path, err.lineno,
            f"Unreadable policy binding `{err.binding}` in {err.path}: "
            f"{err.message}.",
            "Keep `architecture_policies.py` strictly declarative literal AST.",
            side="PARENT")
        for err in pre_res.errors
    ]
    out.extend(
        RatchetViolation(
            "RATCHET_POLICY_PARSE_ERROR", file_path, err.lineno,
            f"Unreadable policy binding `{err.binding}` in {err.path}: "
            f"{err.message}.",
            "Keep `architecture_policies.py` strictly declarative literal AST.")
        for err in post_res.errors
    )
    if out:
        return tuple(out)
    old_to_new, new_to_old = invert_renames(
        renamed_paths, mount_prefix=mount_prefix)
    del_norm = frozenset(
        norm for p in deleted_paths
        if (norm := (normalize_tool_rel_path(p) if mount_prefix is None else
                     strip_tool_mount_prefix(p, mount_prefix))))
    for key in sorted(pre_res.values):
        if key not in post_res.values:
            out.append(
                RatchetViolation(
                    "RATCHET_POLICY_BINDING_DROPPED", file_path,
                    pre_res.lines.get(key, 1),
                    f"Dropped required policy binding `{key}` from `{file_path}`.",
                    f"Restore `{key}` as a literal top-level policy constant.",
                    side="PARENT"))
    post_caps = _compare_adapter_caps(pre_res, post_res, file_path, out)
    _compare_ceilings_and_loc(
        pre_res, post_res, file_path, new_to_old, post_caps, out)
    _compare_path_sets(pre_res, post_res, file_path, new_to_old, out)
    pol_key = "LAYER_IMPORT_POLICIES"
    if pol_key in pre_res.values and pol_key in post_res.values:
        layer_hits = compare_layer_import_policies(
            pre_res.values[pol_key], post_res.values[pol_key],
            file_path=file_path, line=post_res.lines.get(pol_key, 1),
            pre_line=pre_res.lines.get(pol_key, 1),
            old_to_new=old_to_new, new_to_old=new_to_old,
            deleted=del_norm)
        out.extend(
            replace(v, side="PARENT")
            if (v.side is None
                and ("(pre-image)" in v.message or "in pre-image." in v.message))
            else v for v in layer_hits)
    return tuple(out)


__all__ = ["compare_architecture_policies"]
