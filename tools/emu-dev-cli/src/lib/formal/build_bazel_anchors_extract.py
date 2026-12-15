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
"""Pure zero-I/O Starlark AST anchor extraction for `BUILD.bazel`."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Final

from lib.formal.build_bazel_anchors_guards import (
    aug_op_label, call_rule_name, check_load_call, dump_locked_kwargs,
    extract_all_tests_terms, extract_unfiltered_py_test_call,
    is_any_py_test_comp_over_all_srcs, is_ratchet_excl_guard, is_subset_fail_guard, kw_value,
)
from lib.formal.build_bazel_anchors_taint import (
    BuildTaintState, COMP_NODES, GETATTR_TAG, LIST_MUTATORS, free_name_refs,
    propagate_expr_taint_once, split_target_names, target_container_roots,
)
from lib.formal.policy_ast_scan import written_names

__PURE_ZERO_IO__: Final[bool] = True

_Mutation = tuple[str, int, str]

REQUIRED_BUILD_ASSIGNS: Final[tuple[str, ...]] = (
    "TEST_GLOB_PATTERNS", "STANDALONE_TEST_EXCLUDES", "STANDALONE_TEST_TARGETS",
    "PY_TEST_EXCLUDES", "_ALL_PY_TEST_SRCS", "CORE_ONLY_TEST_FILES",
    "CORE_ONLY_EXCLUDED_TESTS",
)
_GUARDED_ANCHORS: Final[frozenset[str]] = (
    frozenset(REQUIRED_BUILD_ASSIGNS) | frozenset({"CORE_ONLY_ROOT_TEST_FILES"})
)
_BUILTIN_NAMES: Final[frozenset[str]] = frozenset({"fail", "glob", "select", "test_suite"})
_CANONICAL_LOAD_SOURCES: Final[dict[str, str]] = {
    "js_test": "@aspect_rules_js//js:defs.bzl",
    "py_library": "@rules_python//python:defs.bzl",
    "py_test": "@rules_python//python:defs.bzl",
}
_SHADOWABLE_NAMES: Final[frozenset[str]] = (
    _GUARDED_ANCHORS | _BUILTIN_NAMES | frozenset(_CANONICAL_LOAD_SOURCES)
)
_ALL_TESTS_LOCKED_KWARGS: Final[tuple[str, ...]] = (
    "tags", "target_compatible_with", "compatible_with",
    "restricted_to", "exec_compatible_with",
)
NEW_STANDALONE_FORBIDDEN_KWS: Final[tuple[str, ...]] = ("args", *_ALL_TESTS_LOCKED_KWARGS)
_STANDALONE_PY_TEST_LOCKED_KWARGS: Final[tuple[str, ...]] = (
    "srcs", "main", *NEW_STANDALONE_FORBIDDEN_KWS,
)
_JS_TEST_LOCKED_KWARGS: Final[tuple[str, ...]] = ("entry_point", *NEW_STANDALONE_FORBIDDEN_KWS)
_PY_TEST_COMP_LOCKED_KWARGS: Final[tuple[str, ...]] = (
    "name", "deps", "imports", *_STANDALONE_PY_TEST_LOCKED_KWARGS,
)
_LOCKED_RULE_KWARG_SPECS: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("py_test", _STANDALONE_PY_TEST_LOCKED_KWARGS),
    ("js_test", _JS_TEST_LOCKED_KWARGS),
    ("test_suite", _ALL_TESTS_LOCKED_KWARGS),
)


def _node_lineno(node: ast.AST, default: int = 1) -> int:
    return getattr(node, "lineno", default)


def _push_comp_children(
    node: ast.AST, cur_ts: BuildTaintState, inner_ts: BuildTaintState,
    stack: list[tuple[ast.AST, BuildTaintState, bool]],
) -> None:
    assert isinstance(node, COMP_NODES)
    for idx, gen in enumerate(node.generators):
        stack.append((gen.iter, cur_ts if idx == 0 else inner_ts, idx > 0))
        stack.append((gen.target, inner_ts, True))
        stack.extend((cond, inner_ts, True) for cond in gen.ifs)
    parts = (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,)
    stack.extend((part, inner_ts, True) for part in parts)


def _scan_expr_node(
    node: ast.AST, cur_ts: BuildTaintState, in_comp: bool,
    line_no: int, mutations: list[_Mutation],
) -> None:
    if isinstance(node, ast.Lambda):
        mutations.append(
            ("<lambda>", line_no, "`lambda` expression is forbidden in `BUILD.bazel`"))
        return
    if in_comp and isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
        for anchor in sorted(cur_ts.expr_tags(node.value) & cur_ts.guarded):
            mutations.append((anchor, line_no, "comprehension subscript assignment"))
        return
    if isinstance(node, ast.Attribute) and node.attr in LIST_MUTATORS:
        for anchor in sorted(cur_ts.expr_tags(node.value) & cur_ts.guarded):
            mutations.append((anchor, line_no, f"`.{node.attr}` mutator access"))
        return
    if isinstance(node, ast.Call):
        check_load_call(
            node, line_no, cur_ts.guarded, _BUILTIN_NAMES, _CANONICAL_LOAD_SOURCES, mutations)
        if GETATTR_TAG in cur_ts.expr_tags(node.func):
            getattr_roots = {
                anchor for arg in (*node.args, *(kw.value for kw in node.keywords))
                for anchor in (cur_ts.expr_tags(arg) & cur_ts.guarded)
            }
            for anchor in sorted(getattr_roots):
                mutations.append((anchor, line_no, "dynamic `getattr(...)` access"))


def _scan_expr_mutations(
    stmt: ast.stmt, taint_state: BuildTaintState, mutations: list[_Mutation],
) -> None:
    comp_states: dict[int, BuildTaintState] = {}
    while propagate_expr_taint_once(stmt, taint_state, comp_states):
        pass
    stmt_line = _node_lineno(stmt)
    stack: list[tuple[ast.AST, BuildTaintState, bool]] = [(stmt, taint_state, False)]
    while stack:
        node, cur_ts, in_comp = stack.pop()
        if isinstance(node, COMP_NODES) and id(node) in comp_states:
            _push_comp_children(node, cur_ts, comp_states[id(node)], stack)
            continue
        _scan_expr_node(node, cur_ts, in_comp, _node_lineno(node, stmt_line), mutations)
        stack.extend((child, cur_ts, in_comp) for child in ast.iter_child_nodes(node))


def _track_target_alias(
    target: ast.AST, value: ast.AST, taint_state: BuildTaintState, alias_map: dict[str, str],
) -> None:
    if isinstance(target, ast.Name):
        if target.id not in taint_state.guarded:
            taint_state.record_exprs_flow((target.id,), (value,), alias_map)
        return
    if isinstance(target, ast.Starred):
        _track_target_alias(target.value, value, taint_state, alias_map)
        return
    if isinstance(target, (ast.Subscript, ast.Attribute)):
        roots = target_container_roots(target, taint_state, alias_map)
        taint_state.record_exprs_flow(roots, (value,), alias_map, container=True)
        return
    if isinstance(target, (ast.Tuple, ast.List)):
        paired = (isinstance(value, (ast.Tuple, ast.List))
                  and len(target.elts) == len(value.elts)
                  and not any(isinstance(e, ast.Starred) for e in (*target.elts, *value.elts)))
        for idx, target_elt in enumerate(target.elts):
            _track_target_alias(
                target_elt, value.elts[idx] if paired else value, taint_state, alias_map)


def _track_assign_aliases(
    targets: list[ast.expr], value: ast.AST, taint_state: BuildTaintState,
) -> None:
    plain = {name for target in targets for name in split_target_names(target)[0]}
    plain -= taint_state.guarded
    alias_map = {name: taint_state.stage_phantom(name) for name in sorted(plain)}
    for name in sorted(plain):
        taint_state.reset_var(name)
    for target in targets:
        _track_target_alias(target, value, taint_state, alias_map)
    for phantom in alias_map.values():
        taint_state.contract_phantom(phantom)


def _flag_assign_target(
    target: ast.AST, line_no: int, taint_state: BuildTaintState,
    shadowable: frozenset[str], mutations: list[_Mutation],
) -> None:
    if isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _flag_assign_target(elt, line_no, taint_state, shadowable, mutations)
        return
    if isinstance(target, ast.Subscript):
        for anchor in sorted(taint_state.expr_tags(target.value) & taint_state.guarded):
            mutations.append((anchor, line_no, "subscript assignment"))
        return
    for name in written_names(target):
        if name in shadowable:
            mutations.append((name, line_no, "non-simple assignment"))


def _flag_aug_assign(
    stmt: ast.AugAssign, line_no: int, taint_state: BuildTaintState,
    shadowable: frozenset[str], mutations: list[_Mutation],
) -> None:
    op_sym = aug_op_label(stmt.op)
    flagged: set[str] = set()
    roots = target_container_roots(stmt.target, taint_state)
    for name in roots:
        if name in shadowable:
            mutations.append((name, line_no, f"augmented assignment (`{op_sym}`)"))
            flagged.add(name)
            continue
        for anchor in sorted(taint_state.taint.get(name, set()) & taint_state.guarded):
            msg = f"aliased augmented assignment (`{op_sym}`) via `{name}`"
            mutations.append((anchor, line_no, msg))
            flagged.add(anchor)
    for anchor in sorted((taint_state.expr_tags(stmt.target) & taint_state.guarded) - flagged):
        mutations.append((anchor, line_no, f"augmented assignment (`{op_sym}`)"))
    taint_state.record_exprs_flow(roots, (stmt.value,), container=True)


def _expand_helper_closure(
    top_assigns: dict[str, list[ast.AST]], seed: set[str],
) -> frozenset[str]:
    helpers: set[str] = set()
    stack = [name for name in seed if name in top_assigns and name not in _GUARDED_ANCHORS]
    while stack:
        name = stack.pop()
        if name in helpers:
            continue
        helpers.add(name)
        stack.extend(
            ref for val in top_assigns[name] for ref in free_name_refs(val)
            if ref in top_assigns and ref not in _GUARDED_ANCHORS and ref not in helpers
        )
    return frozenset(helpers)


def _collect_top_assign_values(tree: ast.Module) -> dict[str, list[ast.AST]]:
    top_assigns: dict[str, list[ast.AST]] = {}
    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign):
            continue
        for name in {n for tgt in stmt.targets for n in split_target_names(tgt)[0]}:
            top_assigns.setdefault(name, []).append(stmt.value)
    return top_assigns


def _collect_rule_kwarg_refs(stmt: ast.stmt, seed: set[str]) -> None:
    for rule, keys in _LOCKED_RULE_KWARG_SPECS:
        hit = call_rule_name(stmt, rule)
        if hit is None or (rule == "test_suite" and hit[1] != "all_tests"):
            continue
        for key in keys:
            if (val := kw_value(hit[0], key)) is not None:
                seed.update(free_name_refs(val))


def _collect_py_test_comp_refs(stmt: ast.stmt, seed: set[str]) -> None:
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.ListComp)):
        return
    py_call = extract_unfiltered_py_test_call(stmt.value)
    if py_call is None:
        return
    comp_excl = {name for gen in stmt.value.generators for name in written_names(gen.target)}
    for key in _PY_TEST_COMP_LOCKED_KWARGS:
        if (val := kw_value(py_call, key)) is not None:
            seed.update(free_name_refs(val) - comp_excl)


def _collect_locked_helper_names(tree: ast.Module) -> tuple[frozenset[str], frozenset[str]]:
    top_assigns = _collect_top_assign_values(tree)
    seed: set[str] = set()
    for stmt in tree.body:
        _collect_rule_kwarg_refs(stmt, seed)
        _collect_py_test_comp_refs(stmt, seed)
    core_seed = {
        ref for key in ("CORE_ONLY_TEST_FILES", "CORE_ONLY_ROOT_TEST_FILES")
        for val in top_assigns.get(key, ()) for ref in free_name_refs(val)
    }
    return (_expand_helper_closure(top_assigns, seed),
            _expand_helper_closure(top_assigns, core_seed))


def _process_top_level_stmt(
    stmt: ast.stmt, assigns: dict[str, ast.AST], lines: dict[str, int],
    duplicates: list[tuple[str, int]], mutations: list[_Mutation],
    taint_state: BuildTaintState, shadowable: frozenset[str],
) -> None:
    line_no = _node_lineno(stmt)
    _scan_expr_mutations(stmt, taint_state, mutations)
    if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)):
        name = stmt.targets[0].id
        if name in _BUILTIN_NAMES or name in _CANONICAL_LOAD_SOURCES:
            mutations.append((name, line_no, "re-assignment shadowing builtin/rule"))
        elif name in assigns and name in taint_state.guarded:
            duplicates.append((name, line_no))
        else:
            assigns[name] = stmt.value
            lines[name] = line_no
            _track_assign_aliases(stmt.targets, stmt.value, taint_state)
        return
    if isinstance(stmt, ast.Assign):
        for target in stmt.targets:
            _flag_assign_target(target, line_no, taint_state, shadowable, mutations)
        _track_assign_aliases(stmt.targets, stmt.value, taint_state)
        return
    if isinstance(stmt, ast.AugAssign):
        _flag_aug_assign(stmt, line_no, taint_state, shadowable, mutations)
        return
    if isinstance(stmt, ast.FunctionDef) and stmt.name in shadowable:
        mutations.append((stmt.name, line_no, "function definition shadow"))


def _collect_top_level_assigns(
    tree: ast.Module, helper_names: frozenset[str],
) -> tuple[dict[str, ast.AST], dict[str, int], list[tuple[str, int]], list[_Mutation]]:
    guarded = _GUARDED_ANCHORS | helper_names
    shadowable = _SHADOWABLE_NAMES | helper_names
    assigns: dict[str, ast.AST] = {}
    lines: dict[str, int] = {}
    duplicates: list[tuple[str, int]] = []
    mutations: list[_Mutation] = []
    taint_state = BuildTaintState(guarded=guarded)
    for stmt in tree.body:
        _process_top_level_stmt(
            stmt, assigns, lines, duplicates, mutations, taint_state, shadowable)
    return assigns, lines, duplicates, mutations


@dataclass
class _RuleScanState:
    py_libs: set[str] = field(default_factory=set)
    py_tests: set[str] = field(default_factory=set)
    js_tests: set[str] = field(default_factory=set)
    suites: set[str] = field(default_factory=set)
    all_tests_refs: frozenset[str] = frozenset()
    all_tests_lits: frozenset[str] = frozenset()
    all_tests_comp_ast: str | None = None
    all_tests_locked_kwargs: dict[str, str] = field(default_factory=dict)
    py_test_comp_locked_kwargs: dict[str, str] = field(default_factory=dict)
    py_test_locked_kwargs: dict[str, dict[str, str]] = field(default_factory=dict)
    py_test_kwargs_unpack: set[str] = field(default_factory=set)
    dup_py_tests: set[str] = field(default_factory=set)
    js_test_locked_kwargs: dict[str, dict[str, str]] = field(default_factory=dict)
    js_test_kwargs_unpack: set[str] = field(default_factory=set)
    dup_js_tests: set[str] = field(default_factory=set)
    locked_kwarg_helpers: dict[str, str] = field(default_factory=dict)
    dup_all_tests: bool = False
    dup_py_test_comp: bool = False
    has_comp: bool = False
    has_subset: bool = False
    has_ratchet_guard: bool = False


def _scan_all_tests_suite(
    call: ast.Call, state: _RuleScanState, lines: dict[str, int], mutations: list[_Mutation],
) -> None:
    if "suite:all_tests" in lines:
        state.dup_all_tests = True
        lines.setdefault("dup_suite:all_tests", call.lineno)
        return
    lines["suite:all_tests"] = call.lineno
    if any(kw.arg is None for kw in call.keywords):
        mutations.append(("all_tests", call.lineno, "`**kwargs` unpacking"))
    refs, lits, comp_ast = extract_all_tests_terms(kw_value(call, "tests"))
    state.all_tests_refs = refs
    state.all_tests_lits = lits
    state.all_tests_comp_ast = comp_ast
    state.all_tests_locked_kwargs = dump_locked_kwargs(call, _ALL_TESTS_LOCKED_KWARGS)


def _record_locked_rule(
    call: ast.Call, name: str, key_prefix: str, lines: dict[str, int], seen: set[str],
    dups: set[str], kw_map: dict[str, dict[str, str]],
    unpacks: set[str], keys: tuple[str, ...],
) -> None:
    if name in seen:
        dups.add(name)
        lines.setdefault(f"dup_{key_prefix}:{name}", call.lineno)
    else:
        kw_map[name] = dump_locked_kwargs(call, keys)
    if any(kw.arg is None for kw in call.keywords):
        unpacks.add(name)
        lines.setdefault(f"unpack_{key_prefix}:{name}", call.lineno)


def _scan_named_rule(stmt: ast.stmt, state: _RuleScanState, lines: dict[str, int]) -> bool:
    rule_specs = (
        ("py_library", state.py_libs, "py_lib", None),
        ("py_test", state.py_tests, "py_test", (
            state.dup_py_tests, state.py_test_locked_kwargs,
            state.py_test_kwargs_unpack, _STANDALONE_PY_TEST_LOCKED_KWARGS)),
        ("js_test", state.js_tests, "js", (
            state.dup_js_tests, state.js_test_locked_kwargs,
            state.js_test_kwargs_unpack, _JS_TEST_LOCKED_KWARGS)),
    )
    for rule, bucket, key_prefix, lock_cfg in rule_specs:
        hit = call_rule_name(stmt, rule)
        if hit is None:
            continue
        call, name = hit
        if lock_cfg is not None:
            _record_locked_rule(call, name, key_prefix, lines, bucket, *lock_cfg)
        bucket.add(name)
        lines.setdefault(f"{key_prefix}:{name}", call.lineno)
        return True
    return False


def _scan_rule_or_comp(
    stmt: ast.stmt, state: _RuleScanState, lines: dict[str, int], mutations: list[_Mutation],
) -> None:
    if _scan_named_rule(stmt, state, lines):
        return
    hit = call_rule_name(stmt, "test_suite")
    if hit is not None:
        call, name = hit
        state.suites.add(name)
        if name == "all_tests":
            _scan_all_tests_suite(call, state, lines, mutations)
        return
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.ListComp)):
        return
    comp = stmt.value
    line_no = _node_lineno(comp, _node_lineno(stmt))
    py_call = extract_unfiltered_py_test_call(comp)
    if py_call is not None:
        if "comp:py_test" in lines:
            state.dup_py_test_comp = True
            lines.setdefault("dup_comp:py_test", line_no)
            return
        state.has_comp = True
        state.py_test_comp_locked_kwargs = dump_locked_kwargs(
            py_call, _PY_TEST_COMP_LOCKED_KWARGS)
        lines["comp:py_test"] = line_no
        return
    if (isinstance(comp.elt, ast.Call) and isinstance(comp.elt.func, ast.Name)
            and comp.elt.func.id == "fail"):
        if is_subset_fail_guard(comp):
            state.has_subset = True
            lines.setdefault("guard:subset", line_no)
        if is_ratchet_excl_guard(comp):
            state.has_ratchet_guard = True
            lines.setdefault("guard:ratchet_excl", line_no)


def scan_build_rules_and_assigns(
    tree: ast.Module,
) -> tuple[dict[str, ast.AST], dict[str, int], list[tuple[str, int]],
           list[_Mutation], _RuleScanState]:
    """Collects top-level assigns, mutations, rules, and fail-guards."""
    helper_names, core_helpers = _collect_locked_helper_names(tree)
    assigns, lines, duplicates, mutations = _collect_top_level_assigns(
        tree, helper_names | core_helpers)
    state = _RuleScanState()
    state.locked_kwarg_helpers = {
        name: ast.dump(assigns[name]) for name in sorted(helper_names) if name in assigns
    }
    for stmt in tree.body:
        _scan_rule_or_comp(stmt, state, lines, mutations)
    # Detect duplicate `py_test` comps even if wrapped, filtered, or unpacking kwargs.
    all_py_comps = sorted(
        (n for n in ast.walk(tree) if is_any_py_test_comp_over_all_srcs(n)), key=_node_lineno)
    if len(all_py_comps) > 1:
        state.dup_py_test_comp = True
        first_line = lines.setdefault("comp:py_test", _node_lineno(all_py_comps[0]))
        dup_line = next(
            (_node_lineno(c) for c in all_py_comps if _node_lineno(c) != first_line),
            _node_lineno(all_py_comps[-1]),
        )
        lines.setdefault("dup_comp:py_test", dup_line)
    return assigns, lines, duplicates, mutations, state


__all__ = [
    "NEW_STANDALONE_FORBIDDEN_KWS", "REQUIRED_BUILD_ASSIGNS", "scan_build_rules_and_assigns",
]
