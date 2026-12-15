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
"""Pure zero-I/O AST scanner and multi-root module import resolver."""

from __future__ import annotations

import ast
from collections.abc import Sequence, Set as AbstractSet
from typing import Final

from core.architecture_eval import extract_module_policy_markers
from core.architecture_types import (
    DYNAMIC_IMPORTLIB_ATTRS,
    FileAstReport,
    ResolvedImportEdge,
    SUBPROCESS_CALL_ATTRS,
    SYS_PATH_MUTATION_ATTRS,
)

__PURE_ZERO_IO__: Final[bool] = True

DEFAULT_SEARCH_ROOTS: Final[tuple[str, ...]] = ("src", ".", "workflows")


def _strip_search_root(
    rel_path: str,
    search_roots: Sequence[str],
) -> tuple[str, tuple[str, ...]]:
    """Strips the matching search root and returns `(root, package_parts)`."""
    parts = [p for p in rel_path.split("/") if p]
    for root in search_roots:
        if root == ".":
            continue
        root_parts = [p for p in root.split("/") if p]
        if parts[:len(root_parts)] == root_parts:
            return root, tuple(parts[len(root_parts):])
    return ".", tuple(parts)


class CanonicalModuleResolver:
    """Resolves `ast.Import` / `ast.ImportFrom` across multi-root layouts."""

    def __init__(
        self,
        repo_py_index: AbstractSet[str] = frozenset(),
        search_roots: tuple[str, ...] = DEFAULT_SEARCH_ROOTS,
    ) -> None:
        self._index: frozenset[str] = frozenset(repo_py_index)
        self._search_roots: tuple[str, ...] = tuple(search_roots)

    @property
    def search_roots(self) -> tuple[str, ...]:
        return self._search_roots

    def resolve_module_path(self, dotted_name: str) -> tuple[str, ...]:
        """Maps a dotted module name to matching repo-relative `.py` paths."""
        if not dotted_name or dotted_name.startswith("<"):
            return ()
        rel_sub = dotted_name.replace(".", "/")
        hits: list[str] = []
        for root in self._search_roots:
            prefix = "" if root == "." else f"{root.rstrip('/')}/"
            mod_file = f"{prefix}{rel_sub}.py"
            pkg_init = f"{prefix}{rel_sub}/__init__.py"
            if mod_file in self._index:
                hits.append(mod_file)
            if pkg_init in self._index:
                hits.append(pkg_init)
        return tuple(hits)

    def _resolve_relative_base(
        self,
        source_rel_path: str,
        level: int,
    ) -> tuple[str, tuple[str, ...] | None]:
        """Returns `(root, base_pkg_parts)` or `(root, None)` on root escape."""
        root, rel_parts = _strip_search_root(source_rel_path,
                                             self._search_roots)
        pkg_parts = rel_parts[:-1]
        up_steps = level - 1
        if up_steps > len(pkg_parts):
            return root, None
        if up_steps == 0:
            return root, pkg_parts
        return root, pkg_parts[:-up_steps]

    def _resolve_with_symbols(
        self,
        base_mod: str,
        sym_mods: frozenset[str],
        *,
        is_src: bool = False,
    ) -> tuple[str, ...]:
        """Resolves `base_mod` and symbol-qualified submodules uniquely."""
        targets: list[str] = list(self.resolve_module_path(base_mod))
        if not targets and is_src and "." in base_mod:
            targets.extend(self.resolve_module_path(base_mod.split(".", 1)[1]))
        for sym in sorted(sym_mods):
            sym_hits = self.resolve_module_path(sym)
            if not sym_hits and is_src and "." in sym:
                sym_hits = self.resolve_module_path(sym.split(".", 1)[1])
            for target in sym_hits:
                if target not in targets:
                    targets.append(target)
        return tuple(targets)

    def _resolve_import(
        self,
        source_rel_path: str,
        node: ast.Import,
        in_type_checking: bool,
    ) -> tuple[ResolvedImportEdge, ...]:
        edges: list[ResolvedImportEdge] = []
        for alias in node.names:
            name = alias.name
            is_src = name.split(".", 1)[0] == "src"
            targets = self._resolve_with_symbols(name,
                                                 frozenset(),
                                                 is_src=is_src)
            edges.append(
                ResolvedImportEdge(
                    source_rel_path=source_rel_path,
                    lineno=node.lineno,
                    canonical_target_paths=targets,
                    base_module=name,
                    is_src_prefixed=is_src,
                    in_type_checking=in_type_checking,
                ))
        return tuple(edges)

    def _resolve_abs_import_from(
        self,
        source_rel_path: str,
        node: ast.ImportFrom,
        in_type_checking: bool,
    ) -> tuple[ResolvedImportEdge, ...]:
        mod = node.module or ""
        is_src = mod.split(".", 1)[0] == "src" if mod else False
        is_wild = any(a.name == "*" for a in node.names)
        sym_mods = frozenset(
            f"{mod}.{a.name}" for a in node.names if a.name != "*" and mod)
        targets = self._resolve_with_symbols(mod, sym_mods, is_src=is_src)
        return (ResolvedImportEdge(
            source_rel_path=source_rel_path,
            lineno=node.lineno,
            canonical_target_paths=targets,
            base_module=mod,
            symbol_qualified_modules=sym_mods,
            is_wildcard=is_wild,
            is_src_prefixed=is_src,
            in_type_checking=in_type_checking,
        ),)

    def _resolve_rel_import_from(
        self,
        source_rel_path: str,
        node: ast.ImportFrom,
        in_type_checking: bool,
    ) -> tuple[ResolvedImportEdge, ...]:
        _, base_parts = self._resolve_relative_base(source_rel_path, node.level)
        is_wild = any(a.name == "*" for a in node.names)
        if base_parts is None:
            suffix = f".{node.module}" if node.module else ""
            sym_mods = frozenset(
                f"<relative-escape>{suffix}.{a.name}" for a in node.names
                if a.name != "*")
            return (ResolvedImportEdge(
                source_rel_path=source_rel_path,
                lineno=node.lineno,
                canonical_target_paths=(),
                base_module=f"<relative-escape>{suffix}",
                symbol_qualified_modules=sym_mods,
                is_relative=True,
                is_wildcard=is_wild,
                in_type_checking=in_type_checking,
            ),)
        if node.module:
            base_mod = ".".join((*base_parts, node.module))
            is_src = base_mod.split(".", 1)[0] == "src"
            sym_mods = frozenset(
                f"{base_mod}.{a.name}" for a in node.names if a.name != "*")
            targets = self._resolve_with_symbols(base_mod,
                                                 sym_mods,
                                                 is_src=is_src)
            return (ResolvedImportEdge(
                source_rel_path=source_rel_path,
                lineno=node.lineno,
                canonical_target_paths=targets,
                base_module=base_mod,
                symbol_qualified_modules=sym_mods,
                is_relative=True,
                is_wildcard=is_wild,
                is_src_prefixed=is_src,
                in_type_checking=in_type_checking,
            ),)
        return self._resolve_bare_rel_names(source_rel_path, node, base_parts,
                                            in_type_checking)

    def _resolve_bare_rel_names(
        self,
        source_rel_path: str,
        node: ast.ImportFrom,
        base_parts: tuple[str, ...],
        in_type_checking: bool,
    ) -> tuple[ResolvedImportEdge, ...]:
        rel_edges: list[ResolvedImportEdge] = []
        base_prefix = ".".join(base_parts)
        for alias in node.names:
            if alias.name == "*":
                rel_edges.append(
                    ResolvedImportEdge(
                        source_rel_path=source_rel_path,
                        lineno=node.lineno,
                        canonical_target_paths=self.resolve_module_path(
                            base_prefix),
                        base_module=base_prefix or "<relative-root>",
                        is_relative=True,
                        is_wildcard=True,
                        in_type_checking=in_type_checking,
                    ))
                continue
            full_mod = (f"{base_prefix}.{alias.name}"
                        if base_prefix else alias.name)
            rel_edges.append(
                ResolvedImportEdge(
                    source_rel_path=source_rel_path,
                    lineno=node.lineno,
                    canonical_target_paths=self.resolve_module_path(full_mod),
                    base_module=base_prefix if base_prefix else alias.name,
                    symbol_qualified_modules=frozenset({full_mod}),
                    is_relative=True,
                    is_src_prefixed=(full_mod.split(".", 1)[0] == "src"),
                    in_type_checking=in_type_checking,
                ))
        return tuple(rel_edges)

    def resolve_node(
        self,
        source_rel_path: str,
        node: ast.Import | ast.ImportFrom,
        *,
        in_type_checking: bool = False,
    ) -> tuple[ResolvedImportEdge, ...]:
        """Resolves an AST import node into canonical `ResolvedImportEdge`s."""
        if isinstance(node, ast.Import):
            return self._resolve_import(source_rel_path, node, in_type_checking)
        if node.level == 0:
            return self._resolve_abs_import_from(source_rel_path, node,
                                                 in_type_checking)
        return self._resolve_rel_import_from(source_rel_path, node,
                                             in_type_checking)


def _is_type_checking_guard(test: ast.AST) -> bool:
    """Returns True for `if TYPE_CHECKING:` or `if typing.TYPE_CHECKING:`."""
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING" and
            isinstance(test.value, ast.Name) and test.value.id == "typing")


class _ArchitectureAstVisitor(ast.NodeVisitor):
    """AST visitor detecting subprocess, sys.path, exit, and import edges."""

    def __init__(self, rel_path: str,
                 resolver: CanonicalModuleResolver) -> None:
        self._rel_path = rel_path
        self._resolver = resolver
        self.subprocess_lines: list[int] = []
        self.unencoded_text_lines: list[int] = []
        self.sys_path_lines: list[int] = []
        self.exit_lines: list[int] = []
        self.dynamic_import_lines: list[int] = []
        self.imported_modules: set[str] = set()
        self.import_edges: list[ResolvedImportEdge] = []
        self._in_type_checking = 0
        self._subprocess_aliases: set[str] = {"subprocess"}
        self._subprocess_fn_aliases: set[str] = set()
        self._sys_aliases: set[str] = {"sys"}
        self._os_aliases: set[str] = {"os"}
        self._exit_fn_aliases: set[str] = {"exit", "quit"}
        self._importlib_aliases: set[str] = set()
        self._importlib_util_aliases: set[str] = set()
        self._dyn_fn_aliases: set[str] = {"__import__"}
        self._builtins_aliases: set[str] = set()

    def visit_If(self, node: ast.If) -> None:
        if _is_type_checking_guard(node.test):
            self._in_type_checking += 1
            for stmt in node.body:
                self.visit(stmt)
            self._in_type_checking -= 1
            for stmt in node.orelse:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        edges = self._resolver.resolve_node(
            self._rel_path,
            node,
            in_type_checking=bool(self._in_type_checking),
        )
        self.import_edges.extend(edges)
        for alias in node.names:
            self.imported_modules.add(alias.name.split(".", 1)[0])
            bound = alias.asname or alias.name
            if alias.name == "subprocess":
                self._subprocess_aliases.add(bound)
            elif alias.name == "sys":
                self._sys_aliases.add(bound)
            elif alias.name == "os":
                self._os_aliases.add(bound)
            elif alias.name == "importlib":
                self._importlib_aliases.add(bound)
            elif alias.name == "importlib.util":
                if alias.asname:
                    self._importlib_util_aliases.add(alias.asname)
                else:
                    self._importlib_aliases.add("importlib")
            elif alias.name == "builtins":
                self._builtins_aliases.add(bound)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        edges = self._resolver.resolve_node(
            self._rel_path,
            node,
            in_type_checking=bool(self._in_type_checking),
        )
        self.import_edges.extend(edges)
        for edge in edges:
            if edge.base_module:
                self.imported_modules.add(edge.base_module.split(".", 1)[0])
        mod = node.module or ""
        if node.level == 0:
            for alias in node.names:
                bound = alias.asname or alias.name
                if mod == "subprocess" and alias.name in SUBPROCESS_CALL_ATTRS:
                    self._subprocess_fn_aliases.add(bound)
                if (mod, alias.name) in (("sys", "exit"), ("os", "_exit")):
                    self._exit_fn_aliases.add(bound)
                if (mod in ("importlib", "importlib.util") and
                        alias.name in DYNAMIC_IMPORTLIB_ATTRS):
                    self._dyn_fn_aliases.add(bound)
                if mod == "importlib" and alias.name == "util":
                    self._importlib_util_aliases.add(bound)
                if mod == "builtins" and alias.name == "__import__":
                    self._dyn_fn_aliases.add(bound)
        self.generic_visit(node)

    def _is_sys_path_expr(self, expr: ast.AST) -> bool:
        return (isinstance(expr, ast.Attribute) and
                isinstance(expr.value, ast.Name) and
                expr.value.id in self._sys_aliases and expr.attr == "path")

    def _is_dynamic_import_call(self, func: ast.AST) -> bool:
        if isinstance(func, ast.Name) and func.id in self._dyn_fn_aliases:
            return True
        if isinstance(func, ast.Attribute):
            if (isinstance(func.value, ast.Name) and
                    func.value.id in self._builtins_aliases and
                    func.attr == "__import__"):
                return True
            if (isinstance(func.value, ast.Name) and
                    func.value.id in (self._importlib_aliases |
                                      self._importlib_util_aliases) and
                    func.attr in DYNAMIC_IMPORTLIB_ATTRS):
                return True
            if (isinstance(func.value, ast.Attribute) and
                    isinstance(func.value.value, ast.Name) and
                    func.value.value.id in self._importlib_aliases and
                    func.value.attr == "util" and
                    func.attr in DYNAMIC_IMPORTLIB_ATTRS):
                return True
        return False

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        is_sub = ((isinstance(func, ast.Attribute) and
                   isinstance(func.value, ast.Name) and
                   func.value.id in self._subprocess_aliases and
                   func.attr in SUBPROCESS_CALL_ATTRS) or
                  (isinstance(func, ast.Name) and
                   func.id in self._subprocess_fn_aliases))
        if is_sub:
            self.subprocess_lines.append(node.lineno)
            has_text = any(
                kw.arg in ("text", "universal_newlines") and
                isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in node.keywords)
            has_enc = any(kw.arg == "encoding" and not (
                isinstance(kw.value, ast.Constant) and kw.value.value is None)
                          for kw in node.keywords)
            if has_text and not has_enc:
                self.unencoded_text_lines.append(node.lineno)
        is_exit = (
            (isinstance(func, ast.Attribute) and
             isinstance(func.value, ast.Name) and
             ((func.value.id in self._sys_aliases and func.attr == "exit") or
              (func.value.id in self._os_aliases and func.attr == "_exit"))) or
            (isinstance(func, ast.Name) and func.id in self._exit_fn_aliases))
        if is_exit:
            self.exit_lines.append(node.lineno)
        if (isinstance(func, ast.Attribute) and
                self._is_sys_path_expr(func.value) and
                func.attr in SYS_PATH_MUTATION_ATTRS):
            self.sys_path_lines.append(node.lineno)
        if self._is_dynamic_import_call(func):
            self.dynamic_import_lines.append(node.lineno)
            self.import_edges.append(
                ResolvedImportEdge(
                    source_rel_path=self._rel_path,
                    lineno=node.lineno,
                    canonical_target_paths=(),
                    base_module="<dynamic>",
                    is_dynamic=True,
                    in_type_checking=bool(self._in_type_checking),
                ))
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for tgt in node.targets:
            if self._is_sys_path_expr(tgt) or (isinstance(
                    tgt, ast.Subscript) and self._is_sys_path_expr(tgt.value)):
                self.sys_path_lines.append(node.lineno)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if self._is_sys_path_expr(node.target):
            self.sys_path_lines.append(node.lineno)
        self.generic_visit(node)


def analyze_python_source(
    source: str,
    rel_path: str = "<memory>",
    *,
    resolver: CanonicalModuleResolver | None = None,
) -> FileAstReport:
    """Parses `source` into an AST and returns its frozen `FileAstReport`."""
    tree = ast.parse(source, filename=rel_path)
    active_resolver = resolver or CanonicalModuleResolver()
    markers = extract_module_policy_markers(tree, filename=rel_path)
    visitor = _ArchitectureAstVisitor(rel_path, active_resolver)
    visitor.visit(tree)
    return FileAstReport(
        rel_path=rel_path,
        subprocess_lines=tuple(visitor.subprocess_lines),
        unencoded_text_lines=tuple(visitor.unencoded_text_lines),
        sys_path_lines=tuple(visitor.sys_path_lines),
        exit_lines=tuple(visitor.exit_lines),
        imported_modules=frozenset(visitor.imported_modules),
        import_edges=tuple(visitor.import_edges),
        dynamic_import_lines=tuple(visitor.dynamic_import_lines),
        markers=markers,
        line_count=len(source.splitlines()),
    )
