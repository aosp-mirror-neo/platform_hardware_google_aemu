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
"""Pure zero-I/O layer-import, zero-I/O, and non-docstring token validators."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence, Set as AbstractSet
from typing import Final

from core.architecture_types import (
    FORBIDDEN_PATHLIB_CLASSES,
    FORBIDDEN_STDLIB_IO_MODULES,
    FORBIDDEN_ZERO_IO_BUILTINS,
    FileAstReport,
    LayerImportPolicy,
)

__PURE_ZERO_IO__: Final[bool] = True


def _matches_dotted_prefix(target: str, prefix: str) -> bool:
    """Returns True if `target` equals `prefix` or is a submodule beneath it."""
    return target == prefix or target.startswith(prefix + ".")


def policy_matches_file(policy: LayerImportPolicy, rel_path: str) -> bool:
    """Returns True when `policy` governs `rel_path`."""
    if rel_path in policy.excluded_exact_paths:
        return False
    if policy.excluded_prefixes and rel_path.startswith(
            policy.excluded_prefixes):
        return False
    if rel_path in policy.exact_paths:
        return True
    return bool(policy.path_prefixes and
                rel_path.startswith(policy.path_prefixes))


def _module_dotted_from_rel(rel_path: str, pkg_name: str) -> str | None:
    """Maps `src/<pkg>/<stem>.py` to `<pkg>.<stem>` (skipping `__init__`)."""
    prefix = f"src/{pkg_name}/"
    if not rel_path.startswith(prefix) or not rel_path.endswith(".py"):
        return None
    inner = rel_path[len(prefix):-3]
    parts = [p for p in inner.split("/") if p]
    if not parts:
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return None
    return ".".join((pkg_name, *parts))


def _check_policy_file_edges(
    policy: LayerImportPolicy,
    rep: FileAstReport,
    merged_scoped: Mapping[str, AbstractSet[str]],
    stdlib_modules: AbstractSet[str],
    authorized_dynamic_paths: AbstractSet[str],
) -> list[str]:
    """Validates one file's import edges against a single policy row."""
    violations: list[str] = []
    rel = rep.rel_path
    scoped_opt = policy.scoped_optional_top_level.get(rel, frozenset())
    if rep.dynamic_import_lines and rel not in authorized_dynamic_paths:
        lines_str = ", ".join(f"L{n}" for n in rep.dynamic_import_lines)
        violations.append(f"{rel}: unauthorized dynamic import at {lines_str} "
                          f"(policy {policy.policy_id!r}).")
    for edge in rep.import_edges:
        if edge.is_dynamic:
            continue
        top = edge.base_module.split(".", 1)[0]
        if edge.is_src_prefixed:
            violations.append(
                f"{rel}:L{edge.lineno}: forbidden 'src.*' import "
                f"{edge.base_module!r} (policy {policy.policy_id!r}).")
            continue
        if top == "<relative-escape>":
            violations.append(
                f"{rel}:L{edge.lineno}: relative import escapes package root "
                f"({edge.base_module!r}, policy {policy.policy_id!r}).")
            continue
        if top in policy.forbidden_top_level and top not in scoped_opt:
            violations.append(
                f"{rel}:L{edge.lineno}: forbidden top-level import {top!r} "
                f"(policy {policy.policy_id!r}).")
        if policy.allowed_top_level:
            allowed = (top in policy.allowed_top_level or top in scoped_opt or
                       (policy.allow_stdlib and top in stdlib_modules))
            if not allowed:
                violations.append(
                    f"{rel}:L{edge.lineno}: disallowed top-level import "
                    f"{top!r} ({edge.base_module!r}) under policy "
                    f"{policy.policy_id!r}.")
        targets = (edge.symbol_qualified_modules or
                   frozenset({edge.base_module}))
        for bad_pref in policy.forbidden_dotted_prefixes:
            if (_matches_dotted_prefix(edge.base_module, bad_pref) or
                    any(_matches_dotted_prefix(t, bad_pref) for t in targets)):
                violations.append(
                    f"{rel}:L{edge.lineno}: forbidden dotted prefix "
                    f"{bad_pref!r} via {edge.base_module!r} "
                    f"(policy {policy.policy_id!r}).")
        if top in merged_scoped:
            if edge.is_wildcard:
                violations.append(
                    f"{rel}:L{edge.lineno}: wildcard import from restricted "
                    f"package {top!r} is forbidden "
                    f"(policy {policy.policy_id!r}).")
            elif (edge.base_module == top and
                  not edge.symbol_qualified_modules):
                violations.append(
                    f"{rel}:L{edge.lineno}: bare 'import {top}' is forbidden "
                    f"under policy {policy.policy_id!r}.")
            else:
                allow_prefs = merged_scoped[top]
                for tgt in sorted(targets):
                    if not any(
                            _matches_dotted_prefix(tgt, ap)
                            for ap in allow_prefs):
                        violations.append(
                            f"{rel}:L{edge.lineno}: disallowed dotted import "
                            f"{tgt!r} under restricted package {top!r} "
                            f"(policy {policy.policy_id!r}).")
    return violations


def validate_layer_imports(
    reports: Mapping[str, FileAstReport],
    policies: Sequence[LayerImportPolicy],
    stdlib_modules: AbstractSet[str],
    *,
    authorized_dynamic_paths: AbstractSet[str] = frozenset(),
    package_exports: Mapping[str, AbstractSet[str]] | None = None,
) -> list[str]:
    """Validates all files against `policies` and per-module markers."""
    violations: list[str] = []
    exports_map = package_exports or {}
    policy_by_id = {p.policy_id: p for p in policies}
    matched_by_id: dict[str, list[str]] = {
        p.policy_id:
            sorted(rel for rel in reports if policy_matches_file(p, rel))
        for p in policies
    }

    derived_dotted: dict[str, dict[str, set[str]]] = {}
    for p in policies:
        buckets: dict[str, set[str]] = {
            pkg: set(prefixes)
            for pkg, prefixes in p.scoped_dotted_allowlists.items()
        }
        pkg = p.derive_self_dotted_package
        if pkg:
            pkg_set = buckets.setdefault(pkg, set())
            for rel in matched_by_id[p.policy_id]:
                mod = _module_dotted_from_rel(rel, pkg)
                if mod:
                    pkg_set.add(mod)
            for sym in exports_map.get(pkg, ()):
                pkg_set.add(f"{pkg}.{sym}")
        derived_dotted[p.policy_id] = buckets

    for p in policies:
        matched = matched_by_id[p.policy_id]
        if not matched and p.allow_empty_until_present:
            continue
        if len(matched) < p.min_matched_files:
            violations.append(
                f"policy {p.policy_id!r} matched {len(matched)} file(s), "
                f"expected >= {p.min_matched_files}.")
        merged_scoped: dict[str, set[str]] = {
            k: set(v) for k, v in derived_dotted[p.policy_id].items()
        }
        for parent_id in p.inherits_scoped_dotted_from:
            if parent_id not in policy_by_id:
                violations.append(
                    f"policy {p.policy_id!r} inherits unknown policy "
                    f"{parent_id!r}.")
                continue
            for pkg, prefixes in derived_dotted[parent_id].items():
                merged_scoped.setdefault(pkg, set()).update(prefixes)
        for rel in matched:
            violations.extend(
                _check_policy_file_edges(
                    p,
                    reports[rel],
                    merged_scoped,
                    stdlib_modules,
                    authorized_dynamic_paths,
                ))

    for rel, rep in sorted(reports.items()):
        bad_prefixes = rep.markers.forbidden_dotted_imports
        if not bad_prefixes:
            continue
        for edge in rep.import_edges:
            if edge.is_dynamic:
                continue
            targets = (edge.symbol_qualified_modules or
                       frozenset({edge.base_module}))
            for bad_pref in bad_prefixes:
                if (_matches_dotted_prefix(edge.base_module, bad_pref) or any(
                        _matches_dotted_prefix(t, bad_pref) for t in targets)):
                    violations.append(
                        f"{rel}:L{edge.lineno}: violates module "
                        f"__FORBIDDEN_DOTTED_IMPORTS__ prefix {bad_pref!r} "
                        f"via {edge.base_module!r}.")
    return violations


def _param_names(args: ast.arguments) -> set[str]:
    """Collects all parameter names introduced by a function/lambda."""
    params = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg:
        params.add(args.vararg.arg)
    if args.kwarg:
        params.add(args.kwarg.arg)
    return params


class _PureZeroIoVisitor(ast.NodeVisitor):
    """AST visitor detecting stdlib I/O hooks inside `__PURE_ZERO_IO__`."""

    def __init__(self, rel_path: str) -> None:
        self.rel_path = rel_path
        self.violations: list[str] = []
        self._pathlib_aliases: set[str] = set()
        self._builtins_aliases: set[str] = set()
        self._forbidden_fn_aliases: set[str] = set()
        self._scopes: list[set[str]] = [set()]

    def _bind_target(self, target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            self._scopes[-1].add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._bind_target(elt)
        elif isinstance(target, ast.Starred):
            self._bind_target(target.value)
        elif isinstance(target, ast.Attribute):
            self.visit(target.value)
        elif isinstance(target, ast.Subscript):
            self.visit(target.value)
            self.visit(target.slice)

    def _visit_fn_header(self,
                         fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in fn.decorator_list:
            self.visit(dec)
        for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
            if arg.annotation is not None:
                self.visit(arg.annotation)
        for extra in (fn.args.vararg, fn.args.kwarg):
            if extra is not None and extra.annotation is not None:
                self.visit(extra.annotation)
        if fn.returns is not None:
            self.visit(fn.returns)
        for dflt in (*fn.args.defaults, *fn.args.kw_defaults):
            if dflt is not None:
                self.visit(dflt)

    def _is_forbidden_builtin(self, name: str) -> bool:
        if name in self._forbidden_fn_aliases:
            return True
        if name not in FORBIDDEN_ZERO_IO_BUILTINS:
            return False
        return not any(name in frame for frame in self._scopes)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            top = alias.name.split(".", 1)[0]
            bound = alias.asname or top
            if top in FORBIDDEN_STDLIB_IO_MODULES:
                self.violations.append(
                    f"{self.rel_path}:L{node.lineno}: forbidden I/O import "
                    f"{alias.name!r} in __PURE_ZERO_IO__ module.")
            elif top == "pathlib":
                self._pathlib_aliases.add(bound)
                if alias.name != "pathlib":
                    self.violations.append(
                        f"{self.rel_path}:L{node.lineno}: pathlib submodule "
                        f"{alias.name!r} is forbidden in __PURE_ZERO_IO__.")
            elif top == "builtins":
                self._builtins_aliases.add(bound)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level != 0:
            return
        mod = node.module or ""
        top = mod.split(".", 1)[0]
        if top in FORBIDDEN_STDLIB_IO_MODULES:
            self.violations.append(
                f"{self.rel_path}:L{node.lineno}: forbidden I/O import "
                f"from {mod!r} in __PURE_ZERO_IO__ module.")
        elif top == "pathlib":
            for alias in node.names:
                if (mod != "pathlib" or
                        alias.name in FORBIDDEN_PATHLIB_CLASSES or
                        alias.name == "*"):
                    self.violations.append(
                        f"{self.rel_path}:L{node.lineno}: concrete pathlib "
                        f"{alias.name!r} from {mod!r} is forbidden in "
                        "__PURE_ZERO_IO__.")
        elif top == "builtins":
            for alias in node.names:
                if (alias.name in FORBIDDEN_ZERO_IO_BUILTINS or
                        alias.name == "*"):
                    self._forbidden_fn_aliases.add(alias.asname or alias.name)
                    self.violations.append(
                        f"{self.rel_path}:L{node.lineno}: forbidden builtin "
                        f"import {alias.name!r} in __PURE_ZERO_IO__.")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scopes[-1].add(node.name)
        for expr in (*node.decorator_list, *node.bases,
                     *(kw.value for kw in node.keywords)):
            self.visit(expr)
        class_scope: set[str] = set()
        self._scopes.append(class_scope)
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                class_scope.add(stmt.name)
                self._visit_fn_header(stmt)
                popped = self._scopes.pop()
                self._scopes.append(_param_names(stmt.args))
                for b_stmt in stmt.body:
                    self.visit(b_stmt)
                self._scopes.pop()
                self._scopes.append(popped)
            else:
                self.visit(stmt)
        self._scopes.pop()

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._scopes[-1].add(node.name)
        self._visit_fn_header(node)
        self._scopes.append(_param_names(node.args))
        for stmt in node.body:
            self.visit(stmt)
        self._scopes.pop()

    visit_FunctionDef = _visit_fn
    visit_AsyncFunctionDef = _visit_fn

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for dflt in (*node.args.defaults, *node.args.kw_defaults):
            if dflt is not None:
                self.visit(dflt)
        self._scopes.append(_param_names(node.args))
        self.visit(node.body)
        self._scopes.pop()

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        for tgt in node.targets:
            self._bind_target(tgt)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
        self._bind_target(node.target)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name):
            base = node.value.id
            if (base in self._pathlib_aliases and
                    node.attr in FORBIDDEN_PATHLIB_CLASSES):
                self.violations.append(
                    f"{self.rel_path}:L{node.lineno}: concrete "
                    f"{base}.{node.attr} is forbidden in __PURE_ZERO_IO__.")
            elif (base in self._builtins_aliases and
                  node.attr in FORBIDDEN_ZERO_IO_BUILTINS):
                self.violations.append(
                    f"{self.rel_path}:L{node.lineno}: {base}.{node.attr} "
                    "is forbidden in __PURE_ZERO_IO__.")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            if self._is_forbidden_builtin(node.func.id):
                self.violations.append(
                    f"{self.rel_path}:L{node.lineno}: forbidden builtin call "
                    f"{node.func.id}() in __PURE_ZERO_IO__ module.")
            for arg in node.args:
                self.visit(arg)
            for kw in node.keywords:
                self.visit(kw.value)
            return
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load) and self._is_forbidden_builtin(
                node.id):
            self.violations.append(
                f"{self.rel_path}:L{node.lineno}: forbidden builtin reference "
                f"{node.id!r} in __PURE_ZERO_IO__ module.")


def validate_pure_zero_io_module(source: str, rel_path: str) -> list[str]:
    """Verifies a `__PURE_ZERO_IO__` module contains zero stdlib I/O hooks."""
    visitor = _PureZeroIoVisitor(rel_path)
    visitor.visit(ast.parse(source, filename=rel_path))
    return visitor.violations


def find_non_docstring_token_hits(
    source: str,
    rel_path: str,
    tokens: Sequence[str],
) -> list[tuple[int, str]]:
    """Checks non-docstring code nodes and literals for forbidden tokens."""
    tree = ast.parse(source, filename=rel_path)
    docstring_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
                node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and
                    isinstance(first.value, ast.Constant) and
                    isinstance(first.value.value, str)):
                docstring_ids.add(id(first.value))

    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        candidates: list[str] = []
        if isinstance(node, ast.Constant):
            if id(node) in docstring_ids:
                continue
            if isinstance(node.value, str):
                candidates.append(node.value)
            elif isinstance(node.value, bytes):
                candidates.append(node.value.decode("utf-8", errors="ignore"))
        elif isinstance(node, ast.Name):
            candidates.append(node.id)
        elif isinstance(node, ast.Attribute):
            candidates.append(node.attr)
        elif isinstance(node,
                        (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            candidates.append(node.name)
        elif isinstance(node, ast.arg):
            candidates.append(node.arg)
        elif isinstance(node, ast.alias):
            candidates.append(node.name)
            if node.asname:
                candidates.append(node.asname)
        elif isinstance(node, ast.ImportFrom) and node.module:
            candidates.append(node.module)
        elif isinstance(node, ast.keyword) and node.arg:
            candidates.append(node.arg)
        lineno = getattr(node, "lineno", 0)
        for text in candidates:
            for tok in tokens:
                if tok in text:
                    hits.append((lineno, tok))
    return sorted(set(hits))
