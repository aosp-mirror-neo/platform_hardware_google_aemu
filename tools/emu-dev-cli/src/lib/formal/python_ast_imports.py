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
"""Pure zero-I/O Python top-level import partitioning and invariance checks."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Final

from lib.formal.normalizer_types import (
    ImportBinding,
    ImportDeltaSummary,
    NormalizationFallbackReason,
)
from lib.formal.python_ast_signature import is_docstring_stmt

__PURE_ZERO_IO__: Final[bool] = True

# Unicode identifier pattern (PEP 3131) for forward-ref annotations.
_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"[^\W\d]\w*")
_STD_IMPORT_TYPES: Final[tuple[type[ast.stmt], ...]] = (
    ast.Import,
    ast.ImportFrom,
)
# String names only (not bare loads) so pure-zero-I/O AST checks pass cleanly.
_DYNAMIC_SCOPE_NAMES: Final[frozenset[str]] = frozenset(
    {"eval", "exec", "globals", "locals", "vars"})
_TYPE_ALIAS_CLS = getattr(ast, "TypeAlias", None)
_TYPE_VAR_CLS = getattr(ast, "TypeVar", None)
_PARAM_SPEC_CLS = getattr(ast, "ParamSpec", None)
_TYPE_VAR_TUPLE_CLS = getattr(ast, "TypeVarTuple", None)


@dataclass(frozen=True)
class ModuleBodyPartition:
    """Structured partition of a Python module body."""

    futures: tuple[tuple[str, str, bool], ...]
    future_alias_order: tuple[tuple[str, tuple[str, ...]], ...]
    slots: tuple[tuple[ast.Import | ast.ImportFrom, ...], ...]
    non_imports: tuple[ast.stmt, ...]
    misplaced_future_line: int | None = None
    module_docstring: ast.stmt | None = None


@dataclass(frozen=True)
class ImportSlotsOutcome:
    """Structured outcome returned by `check_import_slots`."""

    summary: ImportDeltaSummary
    fallback_reason: NormalizationFallbackReason | None = None
    detail: str = ""
    origin_line: int | None = None
    candidate_line: int | None = None


def is_future_import(stmt: ast.stmt) -> bool:
    """Returns True for `from __future__ import ...` statements."""
    return (isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and
            stmt.module == "__future__")


def binding_module_key(binding: ImportBinding) -> str:
    """Returns qualified module identifier (`from . import x` -> `.x`)."""
    if (binding.relative_level > 0 and
            binding.module == "." * binding.relative_level and
            binding.symbol and not binding.is_wildcard):
        return f"{binding.module}{binding.symbol}"
    return binding.module


def extract_import_bindings(
    stmt: ast.Import | ast.ImportFrom,) -> tuple[ImportBinding, ...]:
    """Converts an `ast.Import` / `ast.ImportFrom` into canonical bindings."""
    line = max(1, int(getattr(stmt, "lineno", 1)))
    out: list[ImportBinding] = []
    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            top = alias.name.split(".", 1)[0]
            local = alias.asname if alias.asname is not None else top
            out.append(
                ImportBinding(
                    module=alias.name,
                    symbol="",
                    local_alias=local,
                    line=line,
                    is_explicit_alias=(alias.asname is not None),
                ))
        return tuple(out)
    dots = "." * stmt.level
    mod_name = f"{dots}{stmt.module}" if stmt.module else dots
    for alias in stmt.names:
        is_wild = alias.name == "*"
        local = ("*" if is_wild else
                 alias.asname if alias.asname is not None else alias.name)
        out.append(
            ImportBinding(
                module=mod_name,
                symbol=alias.name,
                local_alias=local,
                is_wildcard=is_wild,
                relative_level=stmt.level,
                line=line,
                is_explicit_alias=(alias.asname is not None),
            ))
    return tuple(out)


def all_ast_imported_modules(tree: ast.Module) -> frozenset[str]:
    """Collects every imported module key anywhere inside `tree`."""
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, _STD_IMPORT_TYPES) and not is_future_import(node):
            for binding in extract_import_bindings(node):
                modules.add(binding_module_key(binding))
    return frozenset(modules)


def all_ast_import_keys(tree: ast.Module) -> frozenset[tuple[object, ...]]:
    """Collects semantic keys of all non-future imports inside `tree`."""
    keys: set[tuple[object, ...]] = set()
    for node in ast.walk(tree):
        if isinstance(node, _STD_IMPORT_TYPES) and not is_future_import(node):
            for binding in extract_import_bindings(node):
                keys.add(binding.semantic_key())
    return frozenset(keys)


def _find_nested_future_line(stmt: ast.stmt) -> int | None:
    """Returns line of any nested `from __future__` inside a compound stmt."""
    for child in ast.walk(stmt):
        if child is not stmt and is_future_import(child):
            return max(1, int(getattr(child, "lineno", 1)))
    return None


def partition_module_body(
    body: Sequence[ast.stmt],
    *,
    strip_docstrings: bool = True,
) -> ModuleBodyPartition:
    """Separates module body into `__future__`, import slots, and statements."""
    futures: set[tuple[str, str, bool]] = set()
    future_aliases: dict[str, list[str]] = {}
    slots: list[list[ast.Import | ast.ImportFrom]] = [[]]
    non_imports: list[ast.stmt] = []
    module_docstring: ast.stmt | None = None
    seen_non_future = False
    misplaced_line: int | None = None

    for idx, stmt in enumerate(body):
        if idx == 0 and is_docstring_stmt(stmt):
            if not strip_docstrings:
                module_docstring = stmt
            continue
        if is_future_import(stmt):
            assert isinstance(stmt, ast.ImportFrom)
            if seen_non_future and misplaced_line is None:
                misplaced_line = max(1, int(getattr(stmt, "lineno", 1)))
            for alias in stmt.names:
                local = alias.asname if alias.asname is not None else alias.name
                futures.add((alias.name, local, alias.asname is not None))
                future_aliases.setdefault(local, []).append(alias.name)
            continue
        seen_non_future = True
        if misplaced_line is None:
            nested = _find_nested_future_line(stmt)
            if nested is not None:
                misplaced_line = nested
        if isinstance(stmt, _STD_IMPORT_TYPES):
            slots[-1].append(stmt)
        else:
            non_imports.append(stmt)
            slots.append([])

    alias_order = tuple((alias, tuple(names))
                        for alias, names in sorted(future_aliases.items())
                        if len(set(names)) > 1)
    return ModuleBodyPartition(
        futures=tuple(sorted(futures)),
        future_alias_order=alias_order,
        slots=tuple(tuple(slot) for slot in slots),
        non_imports=tuple(non_imports),
        misplaced_future_line=misplaced_line,
        module_docstring=module_docstring,
    )


def _scan_dunder_all_value(value: ast.expr, out: set[str]) -> bool:
    """Adds literal `__all__` export names; returns True if value is dynamic."""
    if isinstance(value, (ast.List, ast.Tuple)):
        for elt in value.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                out.add(elt.value)
            else:
                return True
        return False
    return True


def _scan_annotation_strings(node: ast.AST, out: set[str]) -> None:
    """Captures identifier tokens inside quoted forward-ref annotations."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            out.update(_IDENT_RE.findall(sub.value))


def collect_referenced_names(
    stmts: Sequence[ast.stmt],) -> tuple[frozenset[str], bool]:
    """Collects referenced identifiers, annotations, and `__all__` state."""
    refs: set[str] = set()
    dynamic_all = False
    handled_all_targets: set[int] = set()

    for stmt in stmts:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__all__":
                        handled_all_targets.add(id(target))
                        dynamic_all |= _scan_dunder_all_value(node.value, refs)
            elif isinstance(node, ast.AnnAssign):
                if (isinstance(node.target, ast.Name) and
                        node.target.id == "__all__" and node.value is not None):
                    handled_all_targets.add(id(node.target))
                    dynamic_all |= _scan_dunder_all_value(node.value, refs)
                _scan_annotation_strings(node.annotation, refs)
            elif isinstance(node, ast.arg) and node.annotation is not None:
                _scan_annotation_strings(node.annotation, refs)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.returns is not None:
                    _scan_annotation_strings(node.returns, refs)
            elif _TYPE_ALIAS_CLS is not None and isinstance(
                    node, _TYPE_ALIAS_CLS):
                _scan_annotation_strings(node.value, refs)
            elif _TYPE_VAR_CLS is not None and isinstance(node, _TYPE_VAR_CLS):
                if getattr(node, "bound", None) is not None:
                    _scan_annotation_strings(node.bound, refs)
                default_val = getattr(node, "default_value", None)
                if default_val is not None:
                    _scan_annotation_strings(default_val, refs)
            elif (_PARAM_SPEC_CLS is not None and
                  isinstance(node, _PARAM_SPEC_CLS)) or (
                      _TYPE_VAR_TUPLE_CLS is not None and
                      isinstance(node, _TYPE_VAR_TUPLE_CLS)):
                default_val = getattr(node, "default_value", None)
                if default_val is not None:
                    _scan_annotation_strings(default_val, refs)
            elif isinstance(node, (ast.Attribute, ast.Subscript)):
                if (isinstance(node.value, ast.Name) and
                        node.value.id == "__all__"):
                    dynamic_all = True
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name):
                refs.add(node.id)
                if node.id in _DYNAMIC_SCOPE_NAMES:
                    dynamic_all = True
                if (node.id == "__all__" and
                        isinstance(node.ctx, (ast.Store, ast.Del)) and
                        id(node) not in handled_all_targets):
                    dynamic_all = True
    return frozenset(refs), dynamic_all


def _is_redundant_reexport(binding: ImportBinding) -> bool:
    """Returns True for PEP 484 explicit re-exports (`X as X`)."""
    if not binding.is_explicit_alias:
        return False
    if binding.symbol == "":
        return binding.module == binding.local_alias
    return binding.symbol == binding.local_alias


def _conflicting_alias_sequence(
    bindings: Sequence[ImportBinding],
) -> dict[str, tuple[tuple[int, str, str, bool], ...]]:
    """Groups bindings with >1 distinct source under the same `local_alias`."""
    grouped: dict[str, list[tuple[int, str, str, bool]]] = {}
    for b in bindings:
        if b.is_wildcard:
            continue
        grouped.setdefault(b.local_alias, []).append(
            (b.relative_level, b.module, b.symbol, b.is_explicit_alias))
    conflicts: dict[str, tuple[tuple[int, str, str, bool], ...]] = {}
    for alias, entries in grouped.items():
        if len(entries) <= 1:
            continue
        dotted_pkg_only = all(not exp_alias and sym == "" and
                              (mod == alias or mod.startswith(f"{alias}."))
                              for _, mod, sym, exp_alias in entries)
        if not dotted_pkg_only and len(set(entries)) > 1:
            conflicts[alias] = tuple(entries)
    return conflicts


def check_import_slots(
    pre_slots: Sequence[Sequence[ast.Import | ast.ImportFrom]],
    post_slots: Sequence[Sequence[ast.Import | ast.ImportFrom]],
    body_refs: frozenset[str],
    dynamic_all: bool,
    pre_all_mods: frozenset[str],
    post_all_mods: frozenset[str],
) -> ImportSlotsOutcome:
    """Verifies non-expanding, binding-invariant top-level import slots."""
    added_triples: list[tuple[str, str, str]] = []
    removed_triples: list[tuple[str, str, str]] = []
    fail_reason: NormalizationFallbackReason | None = None
    fail_detail = ""
    fail_pre_ln: int | None = None
    fail_post_ln: int | None = None
    all_pre_b: list[ImportBinding] = []
    all_post_b: list[ImportBinding] = []

    for pre_slot, post_slot in zip(pre_slots, post_slots, strict=True):
        pre_b = [b for s in pre_slot for b in extract_import_bindings(s)]
        post_b = [b for s in post_slot for b in extract_import_bindings(s)]
        all_pre_b.extend(pre_b)
        all_post_b.extend(post_b)
        pre_keys = {b.semantic_key(): b for b in pre_b}
        post_keys = {b.semantic_key(): b for b in post_b}
        for key, binding in post_keys.items():
            if key not in pre_keys:
                added_triples.append(binding.binding_triple())
                if fail_reason is None:
                    mod_key = binding_module_key(binding)
                    is_new = mod_key not in pre_all_mods
                    fail_reason = (
                        NormalizationFallbackReason.IMPORT_EXPANSION if is_new
                        else NormalizationFallbackReason.IMPORT_BINDING_CHANGED)
                    fail_detail = (f"Added or moved import binding "
                                   f"{binding.binding_triple()!r} at "
                                   f"L{binding.line}.")
                    fail_post_ln = binding.line
        for key, binding in pre_keys.items():
            if key not in post_keys:
                removed_triples.append(binding.binding_triple())
                if fail_reason is not None:
                    continue
                if binding.is_wildcard:
                    fail_reason = (
                        NormalizationFallbackReason.IMPORT_BINDING_CHANGED)
                    fail_detail = (f"Removed wildcard import "
                                   f"{binding.module!r} at L{binding.line}.")
                    fail_pre_ln = binding.line
                elif _is_redundant_reexport(binding):
                    fail_reason = (
                        NormalizationFallbackReason.IMPORT_BINDING_CHANGED)
                    fail_detail = (f"Removed explicit re-export alias "
                                   f"{binding.local_alias!r} from "
                                   f"{binding.module!r}.")
                    fail_pre_ln = binding.line
                elif dynamic_all or binding.local_alias in body_refs:
                    fail_reason = (
                        NormalizationFallbackReason.IMPORT_BINDING_CHANGED)
                    why = ("dynamic/barrel export scope"
                           if dynamic_all else "referenced symbol")
                    fail_detail = (f"Removed import {binding.local_alias!r} "
                                   f"from {binding.module!r} ({why}).")
                    fail_pre_ln = binding.line

        if fail_reason is None:
            has_wild = any(b.is_wildcard for b in pre_b) or any(
                b.is_wildcard for b in post_b)
            if has_wild and ([b.semantic_key() for b in pre_b]
                             != [b.semantic_key() for b in post_b]):
                fail_reason = (
                    NormalizationFallbackReason.IMPORT_BINDING_CHANGED)
                fail_detail = "Reordered import slot containing wildcard."
        if fail_reason is None:
            if (_conflicting_alias_sequence(pre_b)
                    != _conflicting_alias_sequence(post_b)):
                fail_reason = (
                    NormalizationFallbackReason.IMPORT_BINDING_CHANGED)
                fail_detail = "Reordered or altered shadowing import alias."

    if fail_reason is None:
        if (_conflicting_alias_sequence(all_pre_b)
                != _conflicting_alias_sequence(all_post_b)):
            fail_reason = NormalizationFallbackReason.IMPORT_BINDING_CHANGED
            fail_detail = "Altered cross-slot shadowing import alias."

    if fail_reason is None and not post_all_mods.issubset(pre_all_mods):
        added = ", ".join(sorted(post_all_mods - pre_all_mods))
        fail_reason = NormalizationFallbackReason.IMPORT_EXPANSION
        fail_detail = f"Expanded imported modules: {added}."

    summary = ImportDeltaSummary(
        pre_modules=pre_all_mods,
        post_modules=post_all_mods,
        added_modules=post_all_mods - pre_all_mods,
        removed_modules=pre_all_mods - post_all_mods,
        added_bindings=tuple(added_triples),
        removed_bindings=tuple(removed_triples),
        is_invariant=(fail_reason is None),
        detail=fail_detail,
    )
    return ImportSlotsOutcome(
        summary=summary,
        fallback_reason=fail_reason,
        detail=fail_detail,
        origin_line=fail_pre_ln,
        candidate_line=fail_post_ln,
    )


def append_import_slot_pairs(
    pre_slot: Sequence[ast.Import | ast.ImportFrom],
    post_slot: Sequence[ast.Import | ast.ImportFrom],
    out: list[tuple[int, int]],
) -> None:
    """Adds monotonic line anchors covering a matched top-level import block."""
    if not pre_slot or not post_slot:
        return
    if len(pre_slot) == len(post_slot):
        pre_sig = [
            tuple(b.semantic_key()
                  for b in extract_import_bindings(s))
            for s in pre_slot
        ]
        post_sig = [
            tuple(b.semantic_key()
                  for b in extract_import_bindings(s))
            for s in post_slot
        ]
        if pre_sig == post_sig:
            for p_stmt, q_stmt in zip(pre_slot, post_slot):
                out.append((p_stmt.lineno, q_stmt.lineno))
                if p_stmt.end_lineno and q_stmt.end_lineno:
                    out.append((p_stmt.end_lineno, q_stmt.end_lineno))
            return
    out.append((pre_slot[0].lineno, post_slot[0].lineno))
    out.append(
        (pre_slot[-1].end_lineno or
         pre_slot[-1].lineno, post_slot[-1].end_lineno or post_slot[-1].lineno))


__all__ = (
    "ImportSlotsOutcome",
    "ModuleBodyPartition",
    "all_ast_import_keys",
    "all_ast_imported_modules",
    "append_import_slot_pairs",
    "binding_module_key",
    "check_import_slots",
    "collect_referenced_names",
    "extract_import_bindings",
    "is_future_import",
    "partition_module_body",
)
