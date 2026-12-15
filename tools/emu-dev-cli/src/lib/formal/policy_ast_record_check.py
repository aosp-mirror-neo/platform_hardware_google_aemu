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
"""Pure zero-I/O validators for declarative frozen record classes."""

from __future__ import annotations

import ast
import re
from typing import Any, Final

from lib.formal.policy_ast_fold import AstNodeEvalError, eval_policy_node
from lib.formal.policy_ast_scan_state import (
    FORBIDDEN_FIELD_ANNS,
    PolicyEvalState,
    has_call_or_walrus,
    is_docstring_expr,
    iter_func_signature_exprs,
)

__PURE_ZERO_IO__: Final[bool] = True

PURE_POST_INIT_COERCIONS: Final[frozenset[str]] = frozenset({
    "frozenset",
    "tuple",
})

_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_]\w*")

_ALLOWED_ANN_NODES: Final[tuple[type[ast.AST], ...]] = (
    ast.Attribute,
    ast.BinOp,
    ast.BitOr,
    ast.Constant,
    ast.List,
    ast.Load,
    ast.Name,
    ast.Slice,
    ast.Subscript,
    ast.Tuple,
)


def _str_ann_has_forbidden(raw: str, depth: int) -> bool:
    if depth >= 4 or "\x00" in raw:
        return True
    try:
        parsed = ast.parse(raw, mode="eval").body
    except (ValueError, RecursionError):
        return True
    except SyntaxError:
        return any(tok in FORBIDDEN_FIELD_ANNS for tok in _IDENT_RE.findall(raw))
    return _has_forbidden_field_ann(parsed, depth + 1)


def _has_forbidden_field_ann(ann: ast.AST, depth: int = 0) -> bool:
    for node in ast.walk(ann):
        if not isinstance(node, _ALLOWED_ANN_NODES):
            return True
        if isinstance(node, ast.BinOp) and not isinstance(node.op, ast.BitOr):
            return True
        if isinstance(node, ast.Constant):
            val = node.value
            if not (isinstance(val, str) or val is None or val is Ellipsis):
                return True
            if isinstance(val, str) and _str_ann_has_forbidden(val, depth):
                return True
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_FIELD_ANNS:
            return True
        if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_FIELD_ANNS:
            return True
    return False


def has_pure_func_header(fn: ast.FunctionDef) -> bool:
    """Returns True when a function header has no decorators, calls, or walrus."""
    if fn.decorator_list:
        return False
    return not any(has_call_or_walrus(expr) for expr in iter_func_signature_exprs(fn))


def _is_pure_field_default(
    node: ast.AST | None, st: PolicyEvalState, depth: int = 0
) -> bool:
    if depth > 8:
        return False
    if node is None:
        return True
    if isinstance(node, ast.Constant):
        return node.value is None or isinstance(node.value, (str, int, float, bool))
    if isinstance(node, ast.Name):
        return node.id in st.env and node.id not in st.mutable_names
    if isinstance(node, ast.Tuple):
        return all(_is_pure_field_default(e, st, depth + 1) for e in node.elts)
    return False


def _is_self_attr(node: ast.AST, attr_name: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr_name
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    )


def _same_name_shape(target: ast.AST, elt: ast.AST) -> bool:
    if isinstance(target, ast.Name) and isinstance(elt, ast.Name):
        return target.id == elt.id
    if isinstance(target, ast.Tuple) and isinstance(elt, ast.Tuple):
        return len(target.elts) == len(elt.elts) and all(
            _same_name_shape(t, e) for t, e in zip(target.elts, elt.elts)
        )
    return False


def _is_pure_self_coercion_arg(arg: ast.AST, attr_name: str) -> bool:
    if _is_self_attr(arg, attr_name):
        return True
    if not isinstance(arg, ast.GeneratorExp) or len(arg.generators) != 1:
        return False
    gen = arg.generators[0]
    return (
        not gen.ifs
        and _is_self_attr(gen.iter, attr_name)
        and _same_name_shape(gen.target, arg.elt)
    )


def _is_object_setattr_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "__setattr__"
        and isinstance(node.value, ast.Name)
        and node.value.id == "object"
    )


def _is_pure_self_setattr_stmt(stmt: ast.stmt, st: PolicyEvalState) -> bool:
    if is_docstring_expr(stmt) or isinstance(stmt, ast.Pass):
        return True
    if "object" in st.shadowed:
        return False
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return False
    call = stmt.value
    if not _is_object_setattr_attr(call.func):
        return False
    if call.keywords or len(call.args) != 3:
        return False
    arg0, arg1, arg2 = call.args
    if not (
        isinstance(arg0, ast.Name)
        and arg0.id == "self"
        and isinstance(arg1, ast.Constant)
        and isinstance(arg1.value, str)
    ):
        return False
    if _is_self_attr(arg2, arg1.value):
        return True
    return (
        isinstance(arg2, ast.Call)
        and not arg2.keywords
        and len(arg2.args) == 1
        and isinstance(arg2.func, ast.Name)
        and arg2.func.id in PURE_POST_INIT_COERCIONS
        and arg2.func.id not in st.shadowed
        and _is_pure_self_coercion_arg(arg2.args[0], arg1.value)
    )


def _is_plain_post_init_sig(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if not isinstance(fn, ast.FunctionDef) or fn.name != "__post_init__" or fn.decorator_list:
        return False
    args = fn.args
    return (
        not args.posonlyargs
        and not args.kwonlyargs
        and args.vararg is None
        and args.kwarg is None
        and not args.defaults
        and not args.kw_defaults
        and len(args.args) == 1
        and args.args[0].arg == "self"
    )


def _is_pure_record_method(sub: ast.stmt, st: PolicyEvalState) -> bool:
    if not (isinstance(sub, ast.FunctionDef) and has_pure_func_header(sub)):
        return False
    if sub.name == "__post_init__":
        if not _is_plain_post_init_sig(sub):
            return False
        return all(_is_pure_self_setattr_stmt(s, st) for s in sub.body)
    return not (sub.name.startswith("__") and sub.name.endswith("__"))


def _is_dataclass_target(target: ast.AST) -> bool:
    if isinstance(target, ast.Name):
        return target.id == "dataclass"
    return (
        isinstance(target, ast.Attribute)
        and target.attr == "dataclass"
        and isinstance(target.value, ast.Name)
        and target.value.id == "dataclasses"
    )


def _is_frozen_dataclass_decorator(dec: ast.AST) -> bool:
    if not isinstance(dec, ast.Call) or dec.args or not dec.keywords:
        return False
    for kw in dec.keywords:
        if kw.arg != "frozen" or not (
            isinstance(kw.value, ast.Constant) and kw.value.value is True
        ):
            return False
    return _is_dataclass_target(dec.func)


def _simple_field_name(sub: ast.stmt) -> str | None:
    if isinstance(sub, ast.AnnAssign) and sub.simple and isinstance(sub.target, ast.Name):
        return sub.target.id
    return None


def is_declarative_record_class(stmt: ast.stmt, st: PolicyEvalState) -> bool:
    """Returns True when `stmt` is an allowlisted pure frozen record class."""
    if not (
        isinstance(stmt, ast.ClassDef)
        and stmt.name in st.allowed_records
        and not stmt.bases
        and not stmt.keywords
        and not getattr(stmt, "type_params", ())
    ):
        return False
    if stmt.decorator_list:
        if "dataclass" in st.shadowed or "dataclasses" in st.shadowed:
            return False
        if not all(_is_frozen_dataclass_decorator(d) for d in stmt.decorator_list):
            return False
    seen_fields: set[str] = set()
    seen_default = False
    for sub in stmt.body:
        if is_docstring_expr(sub) or isinstance(sub, ast.Pass) or _is_pure_record_method(sub, st):
            continue
        fname = _simple_field_name(sub)
        if fname is None or not isinstance(sub, ast.AnnAssign) or fname in seen_fields:
            return False
        if not seen_fields and stmt.name == "ProtectedPackageBoundary":
            if fname != "included_subtree_globs":
                return False
        if _has_forbidden_field_ann(sub.annotation):
            return False
        if not _is_pure_field_default(sub.value, st):
            return False
        seen_fields.add(fname)
        if sub.value is not None:
            seen_default = True
        elif seen_default:
            return False
    return True


def record_class_spec(
    stmt: ast.ClassDef,
    st: PolicyEvalState,
) -> tuple[tuple[str, ...], dict[str, Any]]:
    """Extracts declared field order and evaluated literal defaults for a record."""
    fields: list[str] = []
    defaults: dict[str, Any] = {}
    for sub in stmt.body:
        fname = _simple_field_name(sub)
        if fname is None or not isinstance(sub, ast.AnnAssign):
            continue
        fields.append(fname)
        if sub.value is not None:
            try:
                defaults[fname] = eval_policy_node(
                    sub.value,
                    st.env,
                    st.allowed_records,
                    shadowed_names=st.shadowed,
                )
            except AstNodeEvalError as exc:
                st.err(exc.lineno or getattr(sub, "lineno", 1), fname, exc.message)
    return tuple(fields), defaults


__all__ = [
    "PURE_POST_INIT_COERCIONS",
    "has_pure_func_header",
    "is_declarative_record_class",
    "record_class_spec",
]
