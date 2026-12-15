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
"""Pure zero-I/O restricted AST evaluator for policy literals and markers."""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Set as AbstractSet
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from core.architecture_types import (
    ModulePolicyMarkers,
    PolicyAstNodeError,
    validate_and_build_layer_import_policy,
)

__PURE_ZERO_IO__: Final[bool] = True

MAX_POLICY_AST_DEPTH: Final[int] = 64
POLICY_CALL_DISPATCH: Final[frozenset[str]] = frozenset({
    "LayerImportPolicy",
    "MappingProxyType",
    "frozenset",
    "tuple",
})
_POLICY_CALL_DISPATCH = POLICY_CALL_DISPATCH
MUTABLE_CALL_NAMES: Final[frozenset[str]] = frozenset({"dict", "list", "set"})
MARKER_BINDING_NAMES: Final[frozenset[str]] = frozenset({
    "__FORBIDDEN_DOTTED_IMPORTS__",
    "__GATE_CLOSURE_ENTRYPOINT__",
    "__PURE_ZERO_IO__",
})
_MARKER_NAMES = MARKER_BINDING_NAMES


@dataclass(frozen=True)
class PolicyEvalOptions:
    """Knobs shared between `core.architecture_eval` and `lib.formal`."""

    max_depth: int = MAX_POLICY_AST_DEPTH
    freeze_containers: bool = False
    reject_duplicate_keys: bool = False
    allow_mutable_ctors: bool = False
    allowed_records: AbstractSet[str] = frozenset()
    record_factory: Callable[
        [str, tuple[Any, ...], Mapping[str, Any]], Any] | None = None
    shadowed_names: AbstractSet[str] = frozenset()


def _allowed_call_names(opts: PolicyEvalOptions) -> frozenset[str]:
    names = set(POLICY_CALL_DISPATCH)
    if opts.allow_mutable_ctors:
        names.update(MUTABLE_CALL_NAMES)
    if opts.record_factory is not None:
        names.update(opts.allowed_records)
    return frozenset(names)


def _call_target_name(func: ast.AST, opts: PolicyEvalOptions) -> str | None:
    if isinstance(func, ast.Name):
        if func.id in _allowed_call_names(opts):
            return func.id
    if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and
            func.value.id == "types" and func.attr == "MappingProxyType"):
        return "MappingProxyType"
    return None


def _freeze_value(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(item) for item in value)
    if isinstance(value, (dict, MappingProxyType)):
        return MappingProxyType({
            _freeze_value(k): _freeze_value(v) for k, v in value.items()
        })
    return value


def _put_key(
    out: dict[Any, Any],
    key: Any,
    val: Any,
    ln: int,
    reject_dup: bool,
    label: str,
) -> None:
    try:
        exists = key in out
    except TypeError as exc:
        raise PolicyAstNodeError(f"unhashable key in {label}: {exc}",
                                 ln) from exc
    if reject_dup and exists:
        raise PolicyAstNodeError(f"duplicate {label} key {key!r}", ln)
    out[key] = val


def _eval_dict_call(
    node: ast.Call,
    env: Mapping[str, Any],
    opts: PolicyEvalOptions,
    depth: int,
    refs: set[str] | None,
) -> dict[Any, Any]:
    ln = getattr(node, "lineno", 0)
    if len(node.args) > 1:
        raise PolicyAstNodeError(
            f"dict() takes at most 1 positional arg, got {len(node.args)}", ln)
    out: dict[Any, Any] = {}
    if node.args:
        inner = _eval_node(node.args[0], env, opts, depth + 1, refs)
        if isinstance(inner, Mapping):
            out.update(inner)
        elif isinstance(inner, (tuple, list)):
            for pair in inner:
                if not isinstance(pair, (tuple, list)):
                    raise PolicyAstNodeError(
                        f"dict() entries must be 2-tuples, "
                        f"got {type(pair).__name__}", ln)
                if len(pair) != 2:
                    raise PolicyAstNodeError(
                        f"dict() entries must be 2-tuples, got "
                        f"{type(pair).__name__} of length {len(pair)}", ln)
                _put_key(out, pair[0], pair[1], ln, opts.reject_duplicate_keys,
                         "dict()")
        else:
            raise PolicyAstNodeError(
                f"dict() expects mapping/pairs, got {type(inner).__name__}", ln)
    for kw in node.keywords:
        if kw.arg is None:
            raise PolicyAstNodeError("**kwargs forbidden in dict()", ln)
        val = _eval_node(kw.value, env, opts, depth + 1, refs)
        _put_key(out, kw.arg, val, ln, opts.reject_duplicate_keys, "dict()")
    return out


def _eval_seq_call(
    target: str,
    node: ast.Call,
    env: Mapping[str, Any],
    opts: PolicyEvalOptions,
    depth: int,
    refs: set[str] | None,
) -> Any:
    ln = getattr(node, "lineno", 0)
    if node.keywords or len(node.args) > 1:
        raise PolicyAstNodeError(
            f"{target}() expects <= 1 arg and 0 keyword args "
            f"(got {len(node.args)} positional, {len(node.keywords)} keyword)",
            ln)
    if not node.args:
        if target == "frozenset":
            return frozenset()
        if target == "set":
            return set()
        return () if target == "tuple" else []
    inner = _eval_node(node.args[0], env, opts, depth + 1, refs)
    if not isinstance(inner, (list, tuple, set, frozenset)):
        raise PolicyAstNodeError(
            f"{target}() requires sequence/set, got {type(inner).__name__}", ln)
    if target in ("frozenset", "set"):
        try:
            return frozenset(inner) if target == "frozenset" else set(inner)
        except TypeError as exc:
            raise PolicyAstNodeError(f"unhashable item in {target}: {exc}",
                                     ln) from exc
    return tuple(inner) if target == "tuple" else list(inner)


def _eval_policy_call(
    node: ast.Call,
    env: Mapping[str, Any],
    opts: PolicyEvalOptions,
    depth: int,
    refs: set[str] | None,
) -> Any:
    ln = getattr(node, "lineno", 0)
    target = _call_target_name(node.func, opts)
    if target is None:
        allowed = ", ".join(sorted(_allowed_call_names(opts)))
        raise PolicyAstNodeError(
            f"Unsupported policy call {ast.unparse(node.func)!r} at line {ln} "
            f"(allowed: {allowed})", ln)
    if isinstance(node.func, ast.Attribute):
        if (isinstance(node.func.value, ast.Name) and
                node.func.value.id in opts.shadowed_names):
            raise PolicyAstNodeError(
                f"shadowed module {node.func.value.id!r} in policy call", ln)
    elif target in opts.shadowed_names:
        raise PolicyAstNodeError(
            f"shadowed constructor {target!r} in policy call", ln)
    if any(isinstance(a, ast.Starred) for a in node.args):
        raise PolicyAstNodeError(f"Starred args forbidden in {target}()", ln)
    if any(kw.arg is None for kw in node.keywords):
        raise PolicyAstNodeError(f"**kwargs forbidden in {target}()", ln)
    if target in ("frozenset", "set", "tuple", "list"):
        return _eval_seq_call(target, node, env, opts, depth, refs)
    if target == "dict":
        return _eval_dict_call(node, env, opts, depth, refs)
    if target == "MappingProxyType":
        if node.keywords or len(node.args) != 1:
            raise PolicyAstNodeError(
                f"MappingProxyType() expects 1 dict arg and 0 kwargs "
                f"(got {len(node.args)} positional, "
                f"{len(node.keywords)} keyword)", ln)
        inner = _eval_node(node.args[0], env, opts, depth + 1, refs)
        if not isinstance(inner, Mapping):
            raise PolicyAstNodeError(
                f"MappingProxyType() requires mapping, "
                f"got {type(inner).__name__}", ln)
        return MappingProxyType(dict(inner))
    args = tuple(_eval_node(a, env, opts, depth + 1, refs) for a in node.args)
    kwargs = {
        kw.arg: _eval_node(kw.value, env, opts, depth + 1, refs)
        for kw in node.keywords if kw.arg is not None
    }
    if target == "LayerImportPolicy":
        return validate_and_build_layer_import_policy(args, kwargs, lineno=ln)
    if opts.record_factory is not None:
        if opts.freeze_containers:
            args = tuple(_freeze_value(a) for a in args)
            kwargs = {k: _freeze_value(v) for k, v in kwargs.items()}
        return opts.record_factory(target, args, kwargs)
    allowed = ", ".join(sorted(_allowed_call_names(opts)))
    raise PolicyAstNodeError(
        f"Unsupported policy call {target!r} at line {ln} "
        f"(allowed: {allowed})", ln)


def _eval_node(
    node: ast.AST,
    symbols: Mapping[str, Any],
    opts: PolicyEvalOptions,
    depth: int,
    refs: set[str] | None,
) -> Any:
    ln = getattr(node, "lineno", 0)
    if depth > opts.max_depth:
        raise PolicyAstNodeError(
            f"AST nesting exceeds max depth {opts.max_depth}", ln)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (str, int, float, bool)) or node.value is None:
            return node.value
        raise PolicyAstNodeError(
            f"Unsupported constant type: {type(node.value).__name__}", ln)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        val = _eval_node(node.operand, symbols, opts, depth + 1, refs)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise PolicyAstNodeError(
                f"Unary +/- requires numeric literal, got {type(val).__name__}",
                ln)
        return val if isinstance(node.op, ast.UAdd) else -val
    if isinstance(node, (ast.Tuple, ast.List)):
        items = [_eval_node(e, symbols, opts, depth + 1, refs) for e in node.elts]
        return tuple(items) if isinstance(node, ast.Tuple) else items
    if isinstance(node, ast.Set):
        items = [_eval_node(e, symbols, opts, depth + 1, refs) for e in node.elts]
        try:
            return set(items)
        except TypeError as exc:
            raise PolicyAstNodeError(
                f"unhashable item in set literal: {exc}", ln) from exc
    if isinstance(node, ast.Dict):
        out: dict[Any, Any] = {}
        for k_node, v_node in zip(node.keys, node.values):
            if k_node is None:
                raise PolicyAstNodeError("Dict unpacking is forbidden", ln)
            k = _eval_node(k_node, symbols, opts, depth + 1, refs)
            v = _eval_node(v_node, symbols, opts, depth + 1, refs)
            _put_key(out, k, v, ln, opts.reject_duplicate_keys, "dict")
        return out
    if isinstance(node, ast.Name):
        if node.id in symbols:
            if refs is not None:
                refs.add(node.id)
            return symbols[node.id]
        raise PolicyAstNodeError(
            f"Unknown policy symbol reference: {node.id!r}", ln)
    if isinstance(node, ast.Call):
        return _eval_policy_call(node, symbols, opts, depth, refs)
    raise PolicyAstNodeError(
        f"Unsupported AST node {type(node).__name__} at line {ln}", ln)


def eval_pure_policy_ast(
    node: ast.AST,
    *,
    env: Mapping[str, Any] | None = None,
    options: PolicyEvalOptions | None = None,
    depth: int = 0,
    referenced_names: set[str] | None = None,
) -> Any:
    """Deterministically evaluates a restricted literal policy AST node."""
    opts = options if options is not None else PolicyEvalOptions()
    symbols = env if env is not None else MappingProxyType({})
    result = _eval_node(node, symbols, opts, depth, referenced_names)
    return _freeze_value(result) if opts.freeze_containers else result


def is_policy_binding_name(name: str) -> bool:
    """Returns True for marker constants and public ALL_CAPS policy names."""
    return name in MARKER_BINDING_NAMES or (name.isupper() and
                                            not name.startswith("_"))


def single_target_assignment(
    stmt: ast.stmt,
) -> tuple[str | None, ast.AST | None, ast.AST | None]:
    """Returns `(name, value_node, annotation_node)` for a simple binding."""
    if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and
            isinstance(stmt.targets[0], ast.Name)):
        return stmt.targets[0].id, stmt.value, None
    if (isinstance(stmt, ast.AnnAssign) and stmt.simple and
            isinstance(stmt.target, ast.Name) and stmt.value is not None):
        return stmt.target.id, stmt.value, stmt.annotation
    return None, None, None


def _single_target_assignment(
    stmt: ast.stmt,
) -> tuple[str | None, ast.AST | None]:
    name, value_node, _ = single_target_assignment(stmt)
    return name, value_node


def _eval_named_binding(
    value_node: ast.AST,
    filename: str,
    lineno: int,
    name: str,
    *,
    env: Mapping[str, Any] | None = None,
) -> Any:
    try:
        return eval_pure_policy_ast(value_node, env=env)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{filename}:L{lineno}:{name}: {exc}") from exc


def _require_str_items(
    val: Any,
    filename: str,
    lineno: int,
    name: str,
) -> tuple[str, ...]:
    if not isinstance(val, (tuple, list, frozenset, set)):
        raise ValueError(
            f"{filename}:L{lineno}:{name}: must be sequence/set of str, "
            f"got {type(val).__name__}")
    items: list[str] = []
    for elem in val:
        if not isinstance(elem, str):
            raise ValueError(
                f"{filename}:L{lineno}:{name}: elements must be str, "
                f"got {type(elem).__name__}")
        items.append(elem)
    return tuple(items)


def extract_literal_ratchet_spec(
    source_text: str,
    filename: str = "<memory>",
    *,
    target_names: AbstractSet[str] | None = None,
) -> Mapping[str, Any]:
    """Extracts top-level literal policy assignments from `source_text`."""
    tree = ast.parse(source_text, filename=filename)
    extracted: dict[str, Any] = {}
    env: dict[str, Any] = {}
    for stmt in tree.body:
        name, value_node = _single_target_assignment(stmt)
        if name is None or value_node is None:
            continue
        is_target = (name in target_names if target_names is not None else
                     is_policy_binding_name(name))
        if not is_target and not is_policy_binding_name(name):
            continue
        try:
            evaluated = _eval_named_binding(
                value_node, filename, stmt.lineno, name, env=env)
        except ValueError:
            env.pop(name, None)
            if is_target:
                raise
            continue
        env[name] = evaluated
        if is_target:
            extracted[name] = evaluated
    return MappingProxyType(extracted)


def extract_module_policy_markers(
    tree: ast.Module,
    filename: str = "<memory>",
) -> ModulePolicyMarkers:
    """Extracts declarative policy marker constants from top-level AST."""
    pure_zero, gate_entry = False, False
    forbidden: tuple[str, ...] = ()
    for stmt in tree.body:
        name, value_node = _single_target_assignment(stmt)
        if name is None or value_node is None:
            continue
        if name in ("__PURE_ZERO_IO__", "__GATE_CLOSURE_ENTRYPOINT__"):
            val = _eval_named_binding(value_node, filename, stmt.lineno, name)
            if not isinstance(val, bool):
                raise ValueError(
                    f"{filename}:L{stmt.lineno}: {name} must be bool, "
                    f"got {type(val).__name__}")
            if name == "__PURE_ZERO_IO__":
                pure_zero = val
            else:
                gate_entry = val
        elif name == "__FORBIDDEN_DOTTED_IMPORTS__":
            val = _eval_named_binding(value_node, filename, stmt.lineno, name)
            forbidden = tuple(
                sorted(_require_str_items(val, filename, stmt.lineno, name)))
    return ModulePolicyMarkers(
        pure_zero_io=pure_zero,
        gate_closure_entrypoint=gate_entry,
        forbidden_dotted_imports=forbidden,
    )


def extract_package_all_exports(
    source: str,
    rel_path: str = "<memory>",
) -> frozenset[str]:
    """Extracts literal `__all__` export names from a package `__init__.py`."""
    tree = ast.parse(source, filename=rel_path)
    for stmt in tree.body:
        name, value_node = _single_target_assignment(stmt)
        if name == "__all__" and value_node is not None:
            val = _eval_named_binding(value_node, rel_path, stmt.lineno, name)
            return frozenset(
                _require_str_items(val, rel_path, stmt.lineno, name))
    return frozenset()
