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
"""Pure zero-I/O AST scoping helpers and constants for `BUILD.bazel` taint."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

AliasMap = Mapping[str, str] | None
AliasKey = tuple[tuple[str, str], ...] | None

GETATTR_TAG: Final[str] = "<getattr>"
GETATTR_BOX_TAG: Final[str] = "<getattr_box>"
LIST_MUTATORS: Final[frozenset[str]] = frozenset({
    "append", "clear", "extend", "insert", "pop", "popitem",
    "remove", "reverse", "setdefault", "sort", "update",
})
COMP_NODES: Final[tuple[type[ast.AST], ...]] = (
    ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
)
CONTAINER_EXPR_NODES: Final[tuple[type[ast.AST], ...]] = (
    ast.Attribute, ast.List, ast.Tuple, ast.Set, ast.Dict, ast.Call, ast.Lambda, *COMP_NODES,
)


def resolve_alias(name: str, alias_map: AliasMap) -> str:
    """Resolves `name` through an optional simultaneous-assignment alias map."""
    return alias_map.get(name, name) if alias_map else name


def filter_alias_map(alias_map: AliasMap, excluded: set[str]) -> dict[str, str] | None:
    """Drops comprehension-bound names from an optional alias map."""
    if alias_map is None:
        return None
    return {k: v for k, v in alias_map.items() if k not in excluded}


def alias_cache_key(alias_map: AliasMap) -> AliasKey:
    """Builds a hashable cache key for an optional alias map."""
    if not alias_map:
        return None
    return tuple(sorted(alias_map.items()))


def comp_output_exprs(comp: ast.AST) -> tuple[ast.AST, ...]:
    """Returns the output expression tuple of a comprehension AST node."""
    assert isinstance(comp, COMP_NODES)
    return (comp.key, comp.value) if isinstance(comp, ast.DictComp) else (comp.elt,)


def child_container_exprs(node: ast.AST) -> tuple[ast.AST, ...]:
    """Returns immediate child value expressions of a container/branch AST node."""
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return tuple(node.elts)
    if isinstance(node, ast.Dict):
        return tuple(val for val in node.values if val is not None)
    if isinstance(node, ast.IfExp):
        return (node.body, node.orelse)
    if isinstance(node, ast.BoolOp):
        return tuple(node.values)
    return (node.left, node.right) if isinstance(node, ast.BinOp) else ()


def plain_target_names(target: ast.AST) -> list[str]:
    """Extracts plain `ast.Name` targets bound by an assignment/loop target."""
    plain: list[str] = []
    stack: list[ast.AST] = [target]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name):
            plain.append(cur.id)
        elif isinstance(cur, (ast.Tuple, ast.List)):
            stack.extend(reversed(cur.elts))
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
    return plain


def _push_scoped_comp_children(
    comp: ast.AST,
    bound: frozenset[str],
    stack: list[tuple[ast.AST, frozenset[str]]],
) -> None:
    assert isinstance(comp, COMP_NODES)
    cur_bound = set(bound)
    for gen in comp.generators:
        stack.append((gen.iter, frozenset(cur_bound)))
        cur_bound.update(plain_target_names(gen.target))
        gen_bound = frozenset(cur_bound)
        stack.extend((cond, gen_bound) for cond in gen.ifs)
    final_bound = frozenset(cur_bound)
    stack.extend((part, final_bound) for part in comp_output_exprs(comp))


def iter_scoped_nodes(
    node: ast.AST,
    *,
    skip_call_func: bool = False,
) -> list[tuple[ast.AST, frozenset[str]]]:
    """Traverses `node` with comprehension-bound variable sets."""
    out: list[tuple[ast.AST, frozenset[str]]] = []
    stack: list[tuple[ast.AST, frozenset[str]]] = [(node, frozenset())]
    while stack:
        cur, bound = stack.pop()
        out.append((cur, bound))
        if isinstance(cur, COMP_NODES):
            _push_scoped_comp_children(cur, bound, stack)
            continue
        if skip_call_func and isinstance(cur, ast.Call):
            callee = cur.func.value if isinstance(cur.func, ast.Attribute) else cur.func
            if not isinstance(cur.func, ast.Name):
                stack.append((callee, bound))
            stack.extend((a, bound) for a in (*cur.args, *(kw.value for kw in cur.keywords)))
            continue
        stack.extend((child, bound) for child in ast.iter_child_nodes(cur))
    return out


def free_name_refs(node: ast.AST) -> set[str]:
    """Returns `ast.Name` identifiers in `node` not bound by an enclosing comp."""
    return {
        sub.id for sub, bound in iter_scoped_nodes(node)
        if isinstance(sub, ast.Name) and sub.id not in bound
    }


def trackable_refs(node: ast.AST, guarded: frozenset[str]) -> set[str]:
    """Returns non-guarded, non-`getattr` free identifier references in `node`."""
    return free_name_refs(node) - guarded - {"getattr"}


__all__ = [
    "AliasKey",
    "AliasMap",
    "COMP_NODES",
    "CONTAINER_EXPR_NODES",
    "GETATTR_BOX_TAG",
    "GETATTR_TAG",
    "LIST_MUTATORS",
    "alias_cache_key",
    "child_container_exprs",
    "comp_output_exprs",
    "filter_alias_map",
    "free_name_refs",
    "iter_scoped_nodes",
    "plain_target_names",
    "resolve_alias",
    "trackable_refs",
]
