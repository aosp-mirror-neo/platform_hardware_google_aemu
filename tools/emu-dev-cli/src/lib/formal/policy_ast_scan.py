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
"""Pure zero-I/O direct top-level mutation and shadowing scanner for policy ASTs.

Threat model:
- Strict declarative modules (`strict_statements=True`, e.g. policy/manifest
  files) are enforced by a strict AST statement allowlist, including scanning
  allowed helper and record method bodies and requiring declarative-only
  structure if any target is mutable.
- Ordinary modules (`strict_statements=False`, for ratchet markers) are checked
  in module-level statements (including nested control flow), class bodies,
  decorators, defaults, and annotations for accidental rebinding, direct
  container mutations of targets or their dependencies, `import builtins`, and
  direct dynamic namespace calls (`eval`, `exec`, `globals`, `setattr`,
  `__dict__`, `sys.modules`); `global` declarations of targets or their
  dependencies are rejected anywhere. Function and method bodies in non-strict
  mode, indirect aliasing, and adversarial CPython runtime escapes are out of
  scope.
"""

from __future__ import annotations

import ast
from typing import Final

from core.architecture_eval import MUTABLE_CALL_NAMES
from lib.formal.policy_ast_scan_state import (
    ALLOWED_RECORD_ORIGINS,
    DANGEROUS_WRITE_ATTRS,
    DUNDER_NAMESPACE_ATTRS,
    DYNAMIC_MUTATION_CALLS,
    FORBIDDEN_FIELD_ANNS,
    FORBIDDEN_GLOBAL_NAMES,
    MUTATING_METHODS,
    ORIGIN_MODULES,
    POLICY_CONSTRUCTOR_ORIGINS,
    PolicyEvalState,
    SYS_NAMESPACE_ATTRS,
    child_stmts,
    container_root_name,
    iter_func_signature_exprs,
    unwrap_dunder_call,
    written_names,
)
from lib.formal.policy_ast_types import MAX_AST_EVAL_DEPTH

__PURE_ZERO_IO__: Final[bool] = True

_TRY_STMT_TYPES: Final[tuple[type[ast.AST], ...]] = (
    (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
)
_TYPE_ALIAS_TYPE: Final[type[ast.AST] | None] = getattr(ast, "TypeAlias", None)
_EXEMPT_BARE_IMPORTS: Final[frozenset[str]] = frozenset({"dataclasses", "types"})
_OBJECT_UNBOUND_MUTATION_ATTRS: Final[frozenset[str]] = frozenset(
    {"__setattr__", "__delattr__"}
)


def _scan_mutating_method_call(
    fn: ast.Attribute, call: ast.Call, st: PolicyEvalState, ln: int
) -> None:
    is_unbound = isinstance(fn.value, ast.Name) and (
        fn.value.id in MUTABLE_CALL_NAMES
        or (fn.value.id == "object" and fn.attr in _OBJECT_UNBOUND_MUTATION_ATTRS)
    )
    if is_unbound and call.args:
        root = container_root_name(call.args[0])
        if root is not None:
            st.invalidate_mutated_root(root, ln, f"{fn.attr}({root}, ...)")
        return
    root = container_root_name(fn.value)
    if root is not None:
        st.invalidate_mutated_root(root, ln, f"{root}.{fn.attr}()")


def _scan_call_effect(node: ast.Call, st: PolicyEvalState, ln: int) -> None:
    fn = unwrap_dunder_call(node.func)
    if isinstance(fn, ast.Name) and fn.id in DYNAMIC_MUTATION_CALLS:
        st.err(ln, "<module>", f"dynamic call {fn.id}() is forbidden")
        return
    if isinstance(fn, ast.Attribute) and fn.attr in MUTATING_METHODS:
        _scan_mutating_method_call(fn, node, st, ln)


def _check_expr_node(
    sub: ast.AST, st: PolicyEvalState, ln: int, target_deps: set[str]
) -> None:
    sub_ln = getattr(sub, "lineno", ln)
    if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name):
        nm = sub.target.id
        st.note_rebinding(nm)
        if st.want(nm) or nm in target_deps or nm in st.reserved_names:
            st.err(sub_ln, nm, f"walrus assignment to {nm!r} is forbidden")
    elif isinstance(sub, ast.Name) and sub.id in FORBIDDEN_GLOBAL_NAMES:
        st.err(sub_ln, "<module>", f"dynamic namespace reference {sub.id!r} is forbidden")
    elif isinstance(sub, ast.Attribute) and sub.attr in DUNDER_NAMESPACE_ATTRS:
        st.err(sub_ln, "<module>", f"access to {sub.attr!r} is forbidden")
    elif (
        isinstance(sub, ast.Attribute)
        and isinstance(sub.value, ast.Name)
        and sub.value.id == "sys"
        and sub.attr in SYS_NAMESPACE_ATTRS
    ):
        st.err(sub_ln, "<module>", f"access to sys.{sub.attr} is forbidden")
    elif isinstance(sub, ast.Call):
        _scan_call_effect(sub, st, sub_ln)


def scan_expr_effects(node: ast.AST, st: PolicyEvalState, ln: int) -> None:
    """Scans an expression for direct dynamic calls, namespace refs, and mutations."""
    target_deps = st.target_dep_names()
    for sub in ast.walk(node):
        _check_expr_node(sub, st, ln, target_deps)


def _check_global_node(
    node: ast.Global, st: PolicyEvalState, blocked: frozenset[str]
) -> None:
    ln = getattr(node, "lineno", 1)
    for nm in node.names:
        if st.want(nm) or nm in blocked:
            st.err(ln, nm, f"global declaration of {nm!r} is forbidden")


def scan_global_declarations(tree: ast.Module, st: PolicyEvalState) -> None:
    """Rejects `global` declarations targeting extracted bindings or dependencies."""
    check_reserved = st.strict_statements or st.targets is None or bool(st.values)
    blocked = frozenset(st.target_dep_names()) | (
        st.reserved_names if check_reserved else frozenset()
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            _check_global_node(node, st, blocked)


def _scan_write_target(
    target: ast.AST,
    st: PolicyEvalState,
    ln: int,
    *,
    kind: str,
    in_class: bool = False,
) -> None:
    label = f"class {kind}" if in_class else kind
    if isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _scan_write_target(elt, st, ln, kind=kind, in_class=in_class)
        return
    if isinstance(target, ast.Starred):
        _scan_write_target(target.value, st, ln, kind=kind, in_class=in_class)
        return
    if isinstance(target, ast.Subscript):
        scan_expr_effects(target.slice, st, ln)
        scan_expr_effects(target.value, st, ln)
        root = container_root_name(target.value)
        if root is not None:
            st.invalidate_mutated_root(root, ln, f"{label} on {root}[...]")
        return
    if isinstance(target, ast.Attribute):
        scan_expr_effects(target.value, st, ln)
        if (
            target.attr in st.reserved_names
            or target.attr in DANGEROUS_WRITE_ATTRS
            or st.want(target.attr)
        ):
            st.err(ln, target.attr, f"attribute {label} on {target.attr!r} is forbidden")
        if isinstance(target.value, ast.Name) and target.value.id in ORIGIN_MODULES:
            st.shadowed.add(target.value.id)
        root = container_root_name(target.value)
        if root is not None:
            st.invalidate_mutated_root(root, ln, f"{label} on {root}.{target.attr}")
        return
    if not in_class and isinstance(target, ast.Name):
        nm = target.id
        st.note_rebinding(nm)
        if st.want(nm) or nm in st.target_dep_names():
            st.err(ln, nm, f"{label} of {nm!r} is forbidden")


def _is_canonical_from_import(stmt: ast.ImportFrom, alias: ast.alias, bound: str, mod: str) -> bool:
    if stmt.level != 0 or alias.name != bound:
        return False
    expected = POLICY_CONSTRUCTOR_ORIGINS.get(bound, ALLOWED_RECORD_ORIGINS.get(bound))
    if expected is not None:
        return mod in expected
    return bound == "dataclass" and mod == "dataclasses"


def _record_import_binding(
    bound: str,
    st: PolicyEvalState,
    *,
    ln: int,
    in_class: bool,
    is_canonical: bool,
) -> None:
    if in_class:
        return
    st.note_rebinding(bound, shadow_reserved=False)
    if st.want(bound) or bound in st.target_dep_names():
        st.err(ln, bound, f"import binding shadows {bound!r}")
    if bound in st.reserved_names and not is_canonical:
        st.shadowed.add(bound)


def _scan_import(
    stmt: ast.Import | ast.ImportFrom,
    st: PolicyEvalState,
    *,
    in_class: bool = False,
) -> None:
    ln = getattr(stmt, "lineno", 1)
    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            top_mod = alias.name.split(".", 1)[0]
            if top_mod == "builtins":
                st.err(ln, "<module>", "import of 'builtins' is forbidden")
            bound = alias.asname or top_mod
            is_canon = alias.asname is None and alias.name in _EXEMPT_BARE_IMPORTS
            _record_import_binding(bound, st, ln=ln, in_class=in_class, is_canonical=is_canon)
        return
    mod = stmt.module or ""
    top_mod = mod.split(".", 1)[0] if mod else ""
    if top_mod == "builtins":
        st.err(ln, "<module>", "import from 'builtins' is forbidden")
    for alias in stmt.names:
        if alias.name == "*":
            st.err(ln, "<module>", "wildcard import is forbidden")
            continue
        is_bad = (
            alias.name in DUNDER_NAMESPACE_ATTRS
            or alias.name in FORBIDDEN_GLOBAL_NAMES
            or alias.name == "builtins"
            or (top_mod == "sys" and alias.name in SYS_NAMESPACE_ATTRS)
            or (
                st.strict_statements
                and alias.asname is not None
                and alias.name in FORBIDDEN_FIELD_ANNS
            )
        )
        if is_bad:
            st.err(ln, "<module>", f"import of {alias.name!r} is forbidden")
        bound = alias.asname or alias.name
        is_canon = _is_canonical_from_import(stmt, alias, bound, mod)
        _record_import_binding(bound, st, ln=ln, in_class=in_class, is_canonical=is_canon)


def _scan_type_params(node: ast.AST, st: PolicyEvalState, ln: int) -> None:
    for tp in getattr(node, "type_params", ()):
        if (bound := getattr(tp, "bound", None)) is not None:
            scan_expr_effects(bound, st, ln)
        if (default_val := getattr(tp, "default_value", None)) is not None:
            scan_expr_effects(default_val, st, ln)


def _scan_simple_expr_stmt(stmt: ast.stmt, st: PolicyEvalState, ln: int) -> bool:
    if isinstance(stmt, ast.Expr):
        exprs: tuple[ast.AST | None, ...] = (stmt.value,)
    elif isinstance(stmt, ast.Return):
        exprs = (stmt.value,)
    elif isinstance(stmt, ast.Assert):
        exprs = (stmt.test, stmt.msg)
    elif isinstance(stmt, ast.Raise):
        exprs = (stmt.exc, stmt.cause)
    else:
        return False
    for expr in exprs:
        if expr is not None:
            scan_expr_effects(expr, st, ln)
    return True


def _scan_func_header(fn: ast.FunctionDef | ast.AsyncFunctionDef, st: PolicyEvalState) -> None:
    ln = getattr(fn, "lineno", 1)
    for item in (*fn.decorator_list, *iter_func_signature_exprs(fn)):
        scan_expr_effects(item, st, ln)


def _scan_class_stmt(
    stmt: ast.ClassDef,
    st: PolicyEvalState,
    *,
    in_class: bool = False,
    is_allowed_record: bool = False,
    depth: int = 0,
) -> None:
    ln = getattr(stmt, "lineno", 1)
    if not in_class:
        if not is_allowed_record:
            st.note_rebinding(stmt.name)
        if st.want(stmt.name) or stmt.name in st.target_dep_names():
            st.err(ln, stmt.name, f"class definition shadows {stmt.name!r}")
    _scan_type_params(stmt, st, ln)
    kw_vals = [kw.value for kw in stmt.keywords]
    header_exprs = (*stmt.decorator_list, *stmt.bases, *kw_vals)
    for expr in header_exprs:
        scan_expr_effects(expr, st, ln)
    for sub in stmt.body:
        scan_stmt_mutations(sub, st, nested=True, in_class=True, depth=depth + 1)


def _scan_pattern_binds(pattern: ast.AST, st: PolicyEvalState, ln: int) -> None:
    for node in ast.walk(pattern):
        name: str | None = None
        if isinstance(node, (ast.MatchAs, ast.MatchStar)):
            name = node.name
        elif isinstance(node, ast.MatchMapping):
            name = node.rest
        if not name:
            continue
        st.note_rebinding(name)
        if st.want(name) or name in st.target_dep_names():
            st.err(ln, name, f"match pattern binds {name!r}")


def _scan_try_handlers(
    handlers: list[ast.ExceptHandler], st: PolicyEvalState, ln: int, *, in_class: bool
) -> None:
    for handler in handlers:
        h_ln = getattr(handler, "lineno", ln)
        if handler.type is not None:
            scan_expr_effects(handler.type, st, h_ln)
        if not in_class and handler.name:
            st.note_rebinding(handler.name)
            if st.want(handler.name) or handler.name in st.target_dep_names():
                st.err(h_ln, handler.name, f"except target binds {handler.name!r}")


def _scan_compound_headers(
    stmt: ast.stmt, st: PolicyEvalState, ln: int, *, in_class: bool = False
) -> None:
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        scan_expr_effects(stmt.iter, st, ln)
        _scan_write_target(stmt.target, st, ln, kind="loop target", in_class=in_class)
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            scan_expr_effects(item.context_expr, st, ln)
            if item.optional_vars is not None:
                _scan_write_target(
                    item.optional_vars, st, ln, kind="with target", in_class=in_class
                )
    elif isinstance(stmt, _TRY_STMT_TYPES):
        _scan_try_handlers(stmt.handlers, st, ln, in_class=in_class)
    elif isinstance(stmt, (ast.If, ast.While)):
        scan_expr_effects(stmt.test, st, ln)
    elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
        scan_expr_effects(stmt.subject, st, ln)
        for case in stmt.cases:
            scan_expr_effects(case.pattern, st, ln)
            if not in_class:
                _scan_pattern_binds(case.pattern, st, ln)
            if case.guard is not None:
                scan_expr_effects(case.guard, st, ln)


def _scan_augassign_stmt(
    stmt: ast.AugAssign, st: PolicyEvalState, ln: int, *, in_class: bool
) -> None:
    scan_expr_effects(stmt.value, st, ln)
    if isinstance(stmt.target, (ast.Subscript, ast.Attribute)):
        kind = "augassign" if in_class else "augmented assignment"
        _scan_write_target(stmt.target, st, ln, kind=kind, in_class=in_class)
    elif isinstance(stmt.target, ast.Name):
        nm = stmt.target.id
        prefix = "class augassign" if in_class else "augmented assignment on"
        st.invalidate_mutated_root(nm, ln, f"{prefix} {nm!r}")
        if not in_class:
            st.note_rebinding(nm)


def _scan_binding_stmt(
    stmt: ast.stmt, st: PolicyEvalState, ln: int, *, nested: bool, in_class: bool
) -> bool:
    if isinstance(stmt, ast.Assign):
        scan_expr_effects(stmt.value, st, ln)
        for tgt in stmt.targets:
            _scan_write_target(tgt, st, ln, kind="assignment", in_class=in_class)
        return True
    if isinstance(stmt, ast.AnnAssign):
        scan_expr_effects(stmt.annotation, st, ln)
        if stmt.value is not None:
            scan_expr_effects(stmt.value, st, ln)
        is_member = isinstance(stmt.target, (ast.Subscript, ast.Attribute))
        if stmt.value is not None or is_member or nested:
            kind = "assignment" if in_class else "annotated assignment"
            _scan_write_target(stmt.target, st, ln, kind=kind, in_class=in_class)
        return True
    if isinstance(stmt, ast.AugAssign):
        _scan_augassign_stmt(stmt, st, ln, in_class=in_class)
        return True
    if isinstance(stmt, ast.Delete):
        for tgt in stmt.targets:
            _scan_write_target(tgt, st, ln, kind="delete", in_class=in_class)
        return True
    return False


def _scan_func_stmt(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef,
    st: PolicyEvalState,
    *,
    in_class: bool,
    depth: int,
) -> None:
    ln = getattr(stmt, "lineno", 1)
    if not in_class:
        st.note_rebinding(stmt.name)
        if st.want(stmt.name) or stmt.name in st.target_dep_names():
            st.err(ln, stmt.name, f"function definition shadows {stmt.name!r}")
    _scan_func_header(stmt, st)
    if not st.strict_statements:
        return
    for sub in stmt.body:
        scan_stmt_mutations(sub, st, nested=True, in_class=True, depth=depth + 1)


def scan_stmt_mutations(
    stmt: ast.stmt,
    st: PolicyEvalState,
    *,
    nested: bool = False,
    in_class: bool = False,
    is_allowed_record: bool = False,
    depth: int = 0,
) -> None:
    """Scans a statement and nested control flow for target mutations/shadowing."""
    ln = getattr(stmt, "lineno", 1)
    if depth > MAX_AST_EVAL_DEPTH:
        st.err(ln, "<module>", f"statement nesting depth exceeds limit ({MAX_AST_EVAL_DEPTH})")
        return
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        _scan_import(stmt, st, in_class=in_class)
        return
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        _scan_func_stmt(stmt, st, in_class=in_class, depth=depth)
        return
    if isinstance(stmt, ast.ClassDef):
        _scan_class_stmt(
            stmt, st, in_class=in_class, is_allowed_record=is_allowed_record, depth=depth
        )
        return
    if _scan_binding_stmt(stmt, st, ln, nested=nested, in_class=in_class):
        return
    if _scan_simple_expr_stmt(stmt, st, ln):
        return
    if _TYPE_ALIAS_TYPE is not None and isinstance(stmt, _TYPE_ALIAS_TYPE):
        _scan_type_params(stmt, st, ln)
        if isinstance((val_node := getattr(stmt, "value", None)), ast.AST):
            scan_expr_effects(val_node, st, ln)
        if not in_class and isinstance((name_node := getattr(stmt, "name", None)), ast.Name):
            _scan_write_target(name_node, st, ln, kind="type alias")
        return
    _scan_compound_headers(stmt, st, ln, in_class=in_class)
    for sub in child_stmts(stmt):
        scan_stmt_mutations(sub, st, nested=True, in_class=in_class, depth=depth + 1)


__all__ = [
    "scan_expr_effects",
    "scan_global_declarations",
    "scan_stmt_mutations",
    "written_names",
]
