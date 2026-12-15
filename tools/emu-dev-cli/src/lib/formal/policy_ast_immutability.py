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
"""Pure zero-I/O runtime-immutability and mutable-target module validators."""

from __future__ import annotations

import ast
from collections.abc import Set as AbstractSet
import itertools
from typing import Final

from core.architecture_eval import is_policy_binding_name, single_target_assignment
from lib.formal.policy_ast_fold import AstNodeEvalError, eval_policy_node
from lib.formal.policy_ast_scan_state import (
    DYNAMIC_MUTATION_CALLS,
    PolicyEvalState,
    bind_target_names,
    has_call_or_walrus,
    import_bound_names,
    is_docstring_expr,
)

__PURE_ZERO_IO__: Final[bool] = True

_SCOPED_DEF_NODES: Final[tuple[type[ast.AST], ...]] = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
)
_UNSAFE_ZERO_ARG_CALLS: Final[frozenset[str]] = (
    DYNAMIC_MUTATION_CALLS | frozenset({"breakpoint", "getattr", "input"})
)


def _policy_call_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "types"
        and func.attr == "MappingProxyType"
    ):
        return "MappingProxyType"
    return None


def _is_immutable_call(
    node: ast.Call,
    mutable_names: AbstractSet[str],
    allowed_records: AbstractSet[str],
) -> bool:
    callee = _policy_call_name(node.func)
    if callee is None:
        return False
    if callee == "MappingProxyType":
        if node.keywords or len(node.args) != 1:
            return False
        arg = node.args[0]
        if isinstance(arg, ast.Dict):
            if any(k is None for k in arg.keys):
                return False
            items = [n for n in (*arg.keys, *arg.values) if n is not None]
            return all(is_runtime_immutable_expr(n, mutable_names, allowed_records) for n in items)
        return isinstance(arg, ast.Name) and arg.id not in mutable_names
    if callee in ("frozenset", "tuple"):
        if node.keywords or len(node.args) > 1:
            return False
        if not node.args:
            return True
        arg = node.args[0]
        elts = arg.elts if isinstance(arg, (ast.List, ast.Tuple, ast.Set)) else (arg,)
        return all(is_runtime_immutable_expr(e, mutable_names, allowed_records) for e in elts)
    if callee == "LayerImportPolicy":
        return not any(
            isinstance(sub, ast.Name) and sub.id in mutable_names for sub in ast.walk(node)
        )
    if callee in allowed_records:
        all_vals = (*node.args, *(kw.value for kw in node.keywords))
        return all(is_runtime_immutable_expr(v, mutable_names, allowed_records) for v in all_vals)
    return False


def is_runtime_immutable_expr(
    node: ast.AST,
    mutable_names: AbstractSet[str],
    allowed_records: AbstractSet[str],
) -> bool:
    """Returns True when evaluating `node` produces a deep-immutable runtime object."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return is_runtime_immutable_expr(node.operand, mutable_names, allowed_records)
    if isinstance(node, ast.Name):
        return node.id not in mutable_names
    if isinstance(node, ast.Tuple):
        return all(is_runtime_immutable_expr(e, mutable_names, allowed_records) for e in node.elts)
    if isinstance(node, ast.Call):
        return _is_immutable_call(node, mutable_names, allowed_records)
    return False


def _collect_top_bound_names(tree: ast.Module) -> set[str]:
    bound: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            bound.update(import_bound_names(stmt))
        elif isinstance(stmt, _SCOPED_DEF_NODES):
            bound.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            bound.update(itertools.chain.from_iterable(map(bind_target_names, stmt.targets)))
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            bound.add(stmt.target.id)
    return bound


def _is_pure_literal_expr(val_node: ast.AST, st: PolicyEvalState) -> bool:
    """Returns True when `val_node` folds purely from literals with no name lookups."""
    try:
        eval_policy_node(val_node, {}, frozenset(), shadowed_names=st.shadowed)
    except AstNodeEvalError:
        return False
    return True


def _is_safe_unbound_zero_arg_call(
    val_node: ast.AST,
    bound_names: AbstractSet[str],
) -> bool:
    """Allows benign unbound zero-arg calls in non-policy bindings alongside mutable targets."""
    return (
        isinstance(val_node, ast.Call)
        and not val_node.args
        and not val_node.keywords
        and isinstance(val_node.func, ast.Name)
        and val_node.func.id not in bound_names
        and val_node.func.id not in _UNSAFE_ZERO_ARG_CALLS
    )


def validate_mutable_target_module(tree: ast.Module, st: PolicyEvalState) -> None:
    """Enforces declarative-only module structure when any target is mutable."""
    bound_names = _collect_top_bound_names(tree)
    mut = sorted(
        n
        for n in st.values
        if n in st.mutable_names or (st.env_deps.get(n, set()) & st.mutable_names)
    ) or sorted(st.values)
    why = f"mutable target(s) {mut}; use tuple/frozenset/MappingProxyType values"
    for stmt in tree.body:
        ln = getattr(stmt, "lineno", 1)
        if is_docstring_expr(stmt) or isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue
        name, val_node, ann_node = single_target_assignment(stmt)
        if name is not None and val_node is not None:
            if ann_node is not None and has_call_or_walrus(ann_node):
                st.err(ln, name, f"call or walrus in annotation forbidden with {why}")
                continue
            if id(stmt) in st.folded_stmt_ids:
                continue
            if (
                not st.want(name)
                and not is_policy_binding_name(name)
                and (
                    _is_pure_literal_expr(val_node, st)
                    or _is_safe_unbound_zero_arg_call(val_node, bound_names)
                )
            ):
                continue
            st.err(ln, name, f"non-literal assignment to {name!r} forbidden alongside {why}")
            continue
        st.err(ln, "<module>", f"top-level {type(stmt).__name__} forbidden alongside {why}")


__all__ = [
    "is_runtime_immutable_expr",
    "validate_mutable_target_module",
]
