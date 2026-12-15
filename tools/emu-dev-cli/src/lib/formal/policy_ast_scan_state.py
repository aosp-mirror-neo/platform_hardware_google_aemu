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
"""Pure zero-I/O state, constants, and AST helpers for `policy_ast_scan`."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Set as AbstractSet
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from core.architecture_eval import is_policy_binding_name
from lib.formal.policy_ast_fold import BASE_CALL_NAMES
from lib.formal.policy_ast_types import PolicyEvalError

__PURE_ZERO_IO__: Final[bool] = True

MUTATING_METHODS: Final[frozenset[str]] = frozenset({
    "__delattr__", "__delitem__", "__iadd__", "__iand__", "__imul__",
    "__init__", "__ior__", "__isub__", "__ixor__", "__setattr__",
    "__setitem__", "add", "append", "clear", "difference_update",
    "discard", "extend", "insert", "intersection_update", "pop",
    "popitem", "remove", "reverse", "setdefault", "sort",
    "symmetric_difference_update", "update",
})

DYNAMIC_MUTATION_CALLS: Final[frozenset[str]] = frozenset({
    "__build_class__", "__import__", "compile", "delattr", "eval",
    "exec", "globals", "locals", "setattr", "vars",
})

FORBIDDEN_GLOBAL_NAMES: Final[frozenset[str]] = frozenset({
    "__build_class__", "__builtins__", "__import__",
    "eval", "exec", "globals", "locals", "vars",
})

SYS_NAMESPACE_ATTRS: Final[frozenset[str]] = frozenset({
    "_current_frames", "_getframe", "modules",
})

DUNDER_NAMESPACE_ATTRS: Final[frozenset[str]] = frozenset({
    "__builtins__", "__closure__", "__dict__", "__globals__", "f_globals",
})

DANGEROUS_WRITE_ATTRS: Final[frozenset[str]] = (
    DUNDER_NAMESPACE_ATTRS | frozenset({"__base__", "__bases__", "__class__", "__mro__"})
)

POLICY_CONSTRUCTOR_ORIGINS: Final[Mapping[str, frozenset[str]]] = MappingProxyType({
    "MappingProxyType": frozenset({"types"}),
    "LayerImportPolicy": frozenset({"core.architecture_policies", "core.architecture_types"}),
})
ALLOWED_RECORD_ORIGINS: Final[Mapping[str, frozenset[str]]] = MappingProxyType({
    "ProtectedPackageBoundary": frozenset({"lib.formal.manifest"}),
})
ORIGIN_MODULES: Final[frozenset[str]] = frozenset({"dataclasses", "types"}).union(
    *POLICY_CONSTRUCTOR_ORIGINS.values(), *ALLOWED_RECORD_ORIGINS.values(),
)

FORBIDDEN_FIELD_ANNS: Final[frozenset[str]] = frozenset({"ClassVar", "InitVar"})


def unwrap_dunder_call(node: ast.AST) -> ast.AST:
    """Strips trailing `.__call__` attributes from a callee expression."""
    while isinstance(node, ast.Attribute) and node.attr == "__call__":
        node = node.value
    return node


def is_docstring_expr(stmt: ast.stmt) -> bool:
    """Returns True when `stmt` is a bare string literal expression."""
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def has_call_or_walrus(node: ast.AST) -> bool:
    """Returns True when `node` contains any `Call` or `NamedExpr` subtree."""
    return any(isinstance(sub, (ast.Call, ast.NamedExpr)) for sub in ast.walk(node))


def iter_func_signature_exprs(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[ast.AST, ...]:
    """Returns all non-None annotation, default, and PEP 695 type-param expressions."""
    all_args = (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
    raw: list[ast.AST | None] = [
        *fn.args.defaults,
        *fn.args.kw_defaults,
        fn.returns,
        *(a.annotation for a in all_args),
    ]
    if fn.args.vararg is not None:
        raw.append(fn.args.vararg.annotation)
    if fn.args.kwarg is not None:
        raw.append(fn.args.kwarg.annotation)
    for tp in getattr(fn, "type_params", ()):
        raw.append(getattr(tp, "bound", None))
        raw.append(getattr(tp, "default_value", None))
    return tuple(item for item in raw if item is not None)


def container_root_name(node: ast.AST) -> str | None:
    """Returns the base variable name of a direct subscript/attribute chain."""
    cur = node
    while isinstance(cur, (ast.Subscript, ast.Attribute, ast.Starred)):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _collect_target_names(target: ast.AST, *, include_members: bool) -> tuple[str, ...]:
    out: list[str] = []
    stack: list[ast.AST] = [target]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name):
            out.append(cur.id)
        elif isinstance(cur, (ast.Tuple, ast.List)):
            stack.extend(reversed(cur.elts))
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
        elif include_members and isinstance(cur, (ast.Subscript, ast.Attribute)):
            root = container_root_name(cur.value)
            if root is not None:
                out.append(root)
    return tuple(out)


def bind_target_names(target: ast.AST) -> tuple[str, ...]:
    """Returns bare variable names directly bound by an assignment target."""
    return _collect_target_names(target, include_members=False)


def import_bound_names(node: ast.Import | ast.ImportFrom) -> tuple[str, ...]:
    """Returns local variable names bound by an `Import` or `ImportFrom`."""
    if isinstance(node, ast.Import):
        return tuple(a.asname or a.name.split(".", 1)[0] for a in node.names)
    return tuple(a.asname or a.name for a in node.names if a.name != "*")


def written_names(target: ast.AST) -> tuple[str, ...]:
    """Returns variable names bound or mutated via attribute/subscript targets."""
    return _collect_target_names(target, include_members=True)


def child_stmts(stmt: ast.stmt) -> list[ast.stmt]:
    """Returns nested statement lists inside compound statements."""
    match_case_cls = getattr(ast, "match_case", None)
    result: list[ast.stmt] = []
    for child in ast.iter_child_nodes(stmt):
        if isinstance(child, ast.stmt):
            result.append(child)
        elif isinstance(child, ast.ExceptHandler):
            result.extend(child.body)
        elif match_case_cls is not None and isinstance(child, match_case_cls):
            result.extend(child.body)
    return result


@dataclass
class PolicyEvalState:
    """Mutable fold and direct top-level scan state for one AST pass."""

    filename: str
    targets: AbstractSet[str] | None
    allowed_records: AbstractSet[str]
    strict_statements: bool
    values: dict[str, Any] = field(default_factory=dict)
    lines: dict[str, int] = field(default_factory=dict)
    env: dict[str, Any] = field(default_factory=dict)
    env_deps: dict[str, set[str]] = field(default_factory=dict)
    mutable_names: set[str] = field(default_factory=set)
    folded_stmt_ids: set[int] = field(default_factory=set)
    has_mutable_target: bool = False
    shadowed: set[str] = field(default_factory=set)
    errors: list[PolicyEvalError] = field(default_factory=list)

    @property
    def reserved_names(self) -> frozenset[str]:
        """Returns constructors and policy/dataclass keywords checked for shadowing."""
        return (
            BASE_CALL_NAMES
            | frozenset(self.allowed_records)
            | frozenset({"dataclass", "dataclasses", "object", "types"})
        )

    def want(self, name: str) -> bool:
        """Returns True when `name` is an extracted target binding."""
        if self.targets is not None:
            return name in self.targets
        return is_policy_binding_name(name)

    def err(self, lineno: int, binding: str, message: str) -> None:
        """Records a fail-closed diagnostic on this extraction pass."""
        self.errors.append(PolicyEvalError(self.filename, lineno, binding, message))

    def note_rebinding(self, name: str, *, shadow_reserved: bool = True) -> None:
        """Evicts `name` from `env` and records shadowing of reserved names."""
        self.env.pop(name, None)
        if shadow_reserved and name in self.reserved_names:
            self.shadowed.add(name)

    def target_dep_names(self) -> set[str]:
        """Returns all helper names depended on by any extracted target."""
        deps: set[str] = set()
        for tgt, names in self.env_deps.items():
            if self.want(tgt):
                deps.update(names)
        return deps

    def invalidate_mutated_root(self, root: str, lineno: int, reason: str) -> None:
        """Fails closed when a target or target-dep container root is mutated."""
        self.env.pop(root, None)
        hit_targets: set[str] = set()
        if self.want(root):
            hit_targets.add(root)
        for tgt, deps in list(self.env_deps.items()):
            if self.want(tgt) and root in deps:
                hit_targets.add(tgt)
        for tgt in sorted(hit_targets):
            self.env.pop(tgt, None)
            self.err(lineno, tgt, f"mutation of {tgt!r} via {reason} is forbidden")


__all__ = [
    "ALLOWED_RECORD_ORIGINS", "DANGEROUS_WRITE_ATTRS", "DUNDER_NAMESPACE_ATTRS",
    "DYNAMIC_MUTATION_CALLS", "FORBIDDEN_FIELD_ANNS", "FORBIDDEN_GLOBAL_NAMES",
    "MUTATING_METHODS", "ORIGIN_MODULES", "POLICY_CONSTRUCTOR_ORIGINS",
    "PolicyEvalState", "SYS_NAMESPACE_ATTRS", "bind_target_names", "child_stmts",
    "container_root_name", "has_call_or_walrus", "import_bound_names",
    "is_docstring_expr", "iter_func_signature_exprs", "unwrap_dunder_call",
    "written_names",
]
