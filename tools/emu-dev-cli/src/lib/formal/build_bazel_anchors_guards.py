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
"""Pure zero-I/O Starlark literal, glob, and guard predicates for `BUILD.bazel`."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import Final

from lib.formal.build_bazel_anchors_taint import (
    BuildTaintState as BuildTaintState,
    COMP_NODES as COMP_NODES,
    GETATTR_TAG as GETATTR_TAG,
    LIST_MUTATORS as LIST_MUTATORS,
    free_name_refs as free_name_refs,
    propagate_expr_taint_once as propagate_expr_taint_once,
    target_container_roots as target_container_roots,
)

__PURE_ZERO_IO__: Final[bool] = True

_GLOB_ALLOWED_KWS: Final[frozenset[str]] = frozenset({
    "include", "exclude", "allow_empty", "exclude_directories",
})
_RATCHET_TEST_PATH: Final[str] = "tests/core/architecture_ratchet_test.py"
_GUARD_FORBIDDEN_LOOP_VARS: Final[frozenset[str]] = frozenset({
    "_ALL_PY_TEST_SRCS", "CORE_ONLY_TEST_FILES", "fail",
})
_AUG_OPS: Final[tuple[tuple[type[ast.operator], str], ...]] = (
    (ast.Add, "+="), (ast.Sub, "-="), (ast.Mult, "*="), (ast.Div, "/="),
    (ast.FloorDiv, "//="), (ast.Mod, "%="), (ast.BitOr, "|="),
    (ast.BitAnd, "&="), (ast.BitXor, "^="), (ast.LShift, "<<="),
    (ast.RShift, ">>="),
)


def aug_op_label(op: ast.operator) -> str:
    """Formats an AST augmented-assignment operator as a source symbol."""
    return next(
        (label for op_cls, label in _AUG_OPS if isinstance(op, op_cls)),
        f"{type(op).__name__}=",
    )


def kw_value(call: ast.Call, arg_name: str) -> ast.AST | None:
    """Returns the AST value for keyword argument `arg_name`, or None."""
    return next((kw.value for kw in call.keywords if kw.arg == arg_name), None)


def call_rule_name(stmt: ast.stmt, rule: str) -> tuple[ast.Call, str] | None:
    """Matches a top-level `<rule>(name = "...")` expression statement."""
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return None
    call = stmt.value
    if not (isinstance(call.func, ast.Name) and call.func.id == rule):
        return None
    name_node = kw_value(call, "name")
    if isinstance(name_node, ast.Constant) and isinstance(name_node.value, str):
        return call, name_node.value
    return None


def dump_locked_kwargs(call: ast.Call, keys: tuple[str, ...]) -> dict[str, str]:
    """Serializes AST dumps for all present locked keyword arguments."""
    return {
        key: ast.dump(val)
        for key in keys if (val := kw_value(call, key)) is not None
    }


def _check_loaded_symbol(
    local: str, orig: str | None, bzl_path: str, line_no: int,
    guarded: frozenset[str], builtin_names: frozenset[str],
    canonical_load_sources: Mapping[str, str],
    mutations: list[tuple[str, int, str]],
) -> None:
    if local in guarded or local in builtin_names:
        mutations.append((local, line_no, "shadowing `load(...)` call"))
        return
    expected = canonical_load_sources.get(local)
    if expected is not None and (bzl_path != expected or orig != local):
        mutations.append((local, line_no, "non-canonical `load(...)` shadow"))


def check_load_call(
    call: ast.Call, line_no: int, guarded: frozenset[str],
    builtin_names: frozenset[str], canonical_load_sources: Mapping[str, str],
    mutations: list[tuple[str, int, str]],
) -> None:
    """Flags `load(...)` calls that shadow guarded anchors, builtins, or rules."""
    if not (isinstance(call.func, ast.Name) and call.func.id == "load"):
        return
    bzl_path = ""
    if (call.args and isinstance(call.args[0], ast.Constant)
            and isinstance(call.args[0].value, str)):
        bzl_path = call.args[0].value
    for arg in call.args[1:]:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            _check_loaded_symbol(
                arg.value, arg.value, bzl_path, line_no,
                guarded, builtin_names, canonical_load_sources, mutations,
            )
    for kw in call.keywords:
        if kw.arg is None:
            continue
        orig = (
            kw.value.value
            if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
            else None
        )
        _check_loaded_symbol(
            kw.arg, orig, bzl_path, line_no,
            guarded, builtin_names, canonical_load_sources, mutations,
        )


def collect_add_terms(node: ast.AST | None) -> list[ast.AST]:
    """Iteratively splits a `+` chain into leaf terms without deep recursion."""
    terms: list[ast.AST] = []
    stack: list[ast.AST | None] = [node]
    while stack:
        cur = stack.pop()
        if cur is None:
            continue
        if isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Add):
            stack.extend((cur.right, cur.left))
        else:
            terms.append(cur)
    return terms


def _parse_flat_seq(node: ast.List | ast.Tuple) -> tuple[frozenset[str], bool]:
    values: set[str] = set()
    for elt in node.elts:
        if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
            return frozenset(), False
        values.add(elt.value)
    return frozenset(values), True


def parse_flat_str_list(
    node: ast.AST | None, *, allow_refs: bool,
) -> tuple[frozenset[str], frozenset[str], bool]:
    """Parses a flat string literal list (or `+` chain) with optional Name refs."""
    if node is None:
        return frozenset(), frozenset(), True
    if isinstance(node, (ast.List, ast.Tuple)):
        lits, ok = _parse_flat_seq(node)
        return lits, frozenset(), ok
    if allow_refs and isinstance(node, ast.Name):
        return frozenset(), frozenset({node.id}), True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left_lits, left_refs, left_ok = parse_flat_str_list(node.left, allow_refs=allow_refs)
        right_lits, right_refs, right_ok = parse_flat_str_list(
            node.right, allow_refs=allow_refs,
        )
        if left_ok and right_ok:
            return left_lits | right_lits, left_refs | right_refs, True
    return frozenset(), frozenset(), False


def _glob_inc_excl(node: ast.AST | None) -> tuple[ast.AST | None, ast.AST | None] | None:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "glob"):
        return None
    if len(node.args) > 1 or any(kw.arg not in _GLOB_ALLOWED_KWS for kw in node.keywords):
        return None
    inc = node.args[0] if node.args else kw_value(node, "include")
    return inc, kw_value(node, "exclude")


def is_valid_all_py_test_glob(node: ast.AST | None) -> bool:
    """Returns True for `glob(TEST_GLOB_PATTERNS, exclude = PY_TEST_EXCLUDES)`."""
    pair = _glob_inc_excl(node)
    if pair is None:
        return False
    inc, excl = pair
    return (isinstance(inc, ast.Name) and inc.id == "TEST_GLOB_PATTERNS"
            and isinstance(excl, ast.Name) and excl.id == "PY_TEST_EXCLUDES")


def _parse_core_only_glob_call(node: ast.Call) -> tuple[frozenset[str], bool]:
    pair = _glob_inc_excl(node)
    if pair is None:
        return frozenset(), False
    inc, excl = pair
    if not (isinstance(excl, ast.Name) and excl.id == "CORE_ONLY_EXCLUDED_TESTS"):
        return frozenset(), False
    patterns, _, ok = parse_flat_str_list(inc, allow_refs=False)
    return (patterns, True) if ok and patterns else (frozenset(), False)


def _expand_ref_literals(
    refs: set[str], assigns: Mapping[str, ast.AST],
) -> tuple[set[str], set[str], bool]:
    literals: set[str] = set()
    all_refs: set[str] = set(refs)
    seen: set[str] = set()
    stack: list[str] = sorted(refs)
    all_ok = True
    while stack:
        ref = stack.pop()
        if ref in seen:
            continue
        seen.add(ref)
        expr = assigns.get(ref)
        if expr is None:
            continue
        ref_lits, sub_refs, ok = parse_flat_str_list(expr, allow_refs=True)
        if not ok:
            all_ok = False
            continue
        literals.update(ref_lits)
        all_refs.update(sub_refs - assigns.keys())
        stack.extend(sorted(sub_refs - seen))
    return literals, all_refs, all_ok


def _accumulate_core_only_term(
    term: ast.AST, glob_pats: set[str], extra_lits: set[str], extra_refs: set[str],
) -> bool:
    if isinstance(term, ast.Call):
        pats, ok = _parse_core_only_glob_call(term)
        if ok:
            glob_pats.update(pats)
        return ok
    lits, refs, ok = parse_flat_str_list(term, allow_refs=True)
    if ok:
        extra_lits.update(lits)
        extra_refs.update(refs)
    return ok


def parse_core_only_test_files(
    node: ast.AST | None, assigns: Mapping[str, ast.AST],
) -> tuple[bool, frozenset[str], frozenset[str], frozenset[str]]:
    """Validates `CORE_ONLY_TEST_FILES` glob patterns and root-file refs."""
    empty = (False, frozenset(), frozenset(), frozenset())
    if node is None:
        return empty
    glob_pats: set[str] = set()
    extra_lits: set[str] = set()
    extra_refs: set[str] = set()
    for term in collect_add_terms(node):
        if not _accumulate_core_only_term(term, glob_pats, extra_lits, extra_refs):
            return empty
    if not glob_pats:
        return empty
    ref_lits, all_refs, refs_ok = _expand_ref_literals(extra_refs, assigns)
    if not refs_ok:
        return empty
    extra_lits.update(ref_lits)
    return True, frozenset(glob_pats), frozenset(all_refs), frozenset(extra_lits)


def _is_path_not_in_all_srcs(cond: ast.AST, path_var: str) -> bool:
    return (isinstance(cond, ast.Compare) and len(cond.ops) == 1
            and isinstance(cond.ops[0], ast.NotIn)
            and isinstance(cond.left, ast.Name) and cond.left.id == path_var
            and isinstance(cond.comparators[0], ast.Name)
            and cond.comparators[0].id == "_ALL_PY_TEST_SRCS")


def _single_core_only_gen(comp: ast.ListComp) -> tuple[str, ast.AST] | None:
    if len(comp.generators) != 1:
        return None
    gen = comp.generators[0]
    if not (isinstance(gen.target, ast.Name) and isinstance(gen.iter, ast.Name)
            and gen.iter.id == "CORE_ONLY_TEST_FILES" and len(gen.ifs) == 1
            and gen.target.id not in _GUARD_FORBIDDEN_LOOP_VARS):
        return None
    return gen.target.id, gen.ifs[0]


def _has_core_only_table_entry(iter_node: ast.AST) -> bool:
    if not isinstance(iter_node, (ast.List, ast.Tuple)):
        return False
    return any(
        isinstance(elt, (ast.List, ast.Tuple)) and len(elt.elts) == 2
        and isinstance(elt.elts[1], ast.Name) and elt.elts[1].id == "CORE_ONLY_TEST_FILES"
        for elt in iter_node.elts
    )


def is_subset_fail_guard(comp: ast.ListComp) -> bool:
    """Returns True for an active `CORE_ONLY_TEST_FILES <= _ALL_PY_TEST_SRCS` guard."""
    single = _single_core_only_gen(comp)
    if single is not None:
        return _is_path_not_in_all_srcs(single[1], single[0])
    if len(comp.generators) != 2:
        return False
    outer_gen = comp.generators[0]
    inner_gen = comp.generators[1]
    shadows = any(
        isinstance(sub, ast.Name) and sub.id in _GUARD_FORBIDDEN_LOOP_VARS
        for sub in ast.walk(outer_gen.target)
    )
    if (outer_gen.ifs or not isinstance(outer_gen.target, (ast.Tuple, ast.List))
            or len(outer_gen.target.elts) != 2
            or not isinstance(outer_gen.target.elts[0], ast.Name)
            or not isinstance(outer_gen.target.elts[1], ast.Name)
            or shadows or not _has_core_only_table_entry(outer_gen.iter)):
        return False
    paths_var = outer_gen.target.elts[1].id
    return (isinstance(inner_gen.target, ast.Name)
            and isinstance(inner_gen.iter, ast.Name) and inner_gen.iter.id == paths_var
            and len(inner_gen.ifs) == 1
            and inner_gen.target.id not in _GUARD_FORBIDDEN_LOOP_VARS
            and _is_path_not_in_all_srcs(inner_gen.ifs[0], inner_gen.target.id))


def is_ratchet_excl_guard(comp: ast.ListComp) -> bool:
    """Returns True for an active guard excluding `architecture_ratchet_test.py`."""
    single = _single_core_only_gen(comp)
    if single is None:
        return False
    path_var, cond = single
    if not (isinstance(cond, ast.Compare) and len(cond.ops) == 1):
        return False
    op = cond.ops[0]
    left = cond.left
    right = cond.comparators[0]
    if isinstance(op, ast.Eq):
        left_match = (isinstance(left, ast.Name) and left.id == path_var
                      and isinstance(right, ast.Constant)
                      and right.value == _RATCHET_TEST_PATH)
        right_match = (isinstance(right, ast.Name) and right.id == path_var
                       and isinstance(left, ast.Constant)
                       and left.value == _RATCHET_TEST_PATH)
        return left_match or right_match
    if (isinstance(op, ast.In) and isinstance(left, ast.Name) and left.id == path_var
            and isinstance(right, (ast.List, ast.Tuple, ast.Set))):
        return any(
            isinstance(elt, ast.Constant) and elt.value == _RATCHET_TEST_PATH
            for elt in right.elts
        )
    return False


def is_any_py_test_comp_over_all_srcs(node: ast.AST) -> bool:
    """Returns True for any list comp emitting `py_test` over `_ALL_PY_TEST_SRCS`."""
    return (isinstance(node, ast.ListComp) and isinstance(node.elt, ast.Call)
            and isinstance(node.elt.func, ast.Name) and node.elt.func.id == "py_test"
            and any(isinstance(gen.iter, ast.Name) and gen.iter.id == "_ALL_PY_TEST_SRCS"
                    for gen in node.generators))


def extract_unfiltered_py_test_call(comp: ast.ListComp) -> ast.Call | None:
    """Returns the inner `py_test(...)` call of a clean `_ALL_PY_TEST_SRCS` comp."""
    if (not (isinstance(comp.elt, ast.Call) and is_any_py_test_comp_over_all_srcs(comp))
            or any(kw.arg is None for kw in comp.elt.keywords)
            or len(comp.generators) != 1):
        return None
    gen = comp.generators[0]
    srcs = kw_value(comp.elt, "srcs")
    valid_srcs = (isinstance(srcs, (ast.List, ast.Tuple)) and len(srcs.elts) == 1
                  and isinstance(srcs.elts[0], ast.Name)
                  and isinstance(gen.target, ast.Name)
                  and srcs.elts[0].id == gen.target.id)
    return None if gen.ifs or not valid_srcs else comp.elt


def extract_all_tests_terms(
    tests_node: ast.AST | None,
) -> tuple[frozenset[str], frozenset[str], str | None]:
    """Extracts identifier refs, string literals, and comp AST from `all_tests.tests`."""
    refs: set[str] = set()
    lits: set[str] = set()
    comps: list[ast.ListComp] = []
    for term in collect_add_terms(tests_node):
        if isinstance(term, ast.Name):
            refs.add(term.id)
            continue
        if isinstance(term, (ast.List, ast.Tuple)):
            lits.update(
                elt.value for elt in term.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            )
            continue
        if (isinstance(term, ast.ListComp) and len(term.generators) == 1
                and isinstance(term.generators[0].iter, ast.Name)
                and term.generators[0].iter.id == "_ALL_PY_TEST_SRCS"):
            comps.append(term)
    comp_ast = ast.dump(comps[0]) if len(comps) == 1 else None
    if comp_ast is not None:
        refs.add("_ALL_PY_TEST_SRCS")
    return frozenset(refs), frozenset(lits), comp_ast


__all__ = [
    "BuildTaintState", "COMP_NODES", "GETATTR_TAG", "LIST_MUTATORS",
    "aug_op_label", "call_rule_name", "check_load_call", "collect_add_terms",
    "dump_locked_kwargs", "extract_all_tests_terms", "extract_unfiltered_py_test_call",
    "free_name_refs", "is_any_py_test_comp_over_all_srcs", "is_ratchet_excl_guard",
    "is_subset_fail_guard", "is_valid_all_py_test_glob", "kw_value",
    "parse_core_only_test_files", "parse_flat_str_list",
    "propagate_expr_taint_once", "target_container_roots",
]
