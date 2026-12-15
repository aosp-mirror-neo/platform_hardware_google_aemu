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
"""Pure zero-I/O monotonic comparator for `BUILD.bazel` Starlark anchors."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import Final

from lib.formal.build_bazel_anchors_extract import (
    NEW_STANDALONE_FORBIDDEN_KWS, REQUIRED_BUILD_ASSIGNS, scan_build_rules_and_assigns,
)
from lib.formal.build_bazel_anchors_guards import (
    is_valid_all_py_test_glob, parse_core_only_test_files, parse_flat_str_list,
)
from lib.formal.policy_ast_types import (
    BuildBazelAnchors, PolicyEvalError, RatchetViolation, parse_module_safe,
)

__PURE_ZERO_IO__: Final[bool] = True

REQUIRED_BUILD_PY_LIBS: Final[tuple[str, ...]] = (
    "emu_core", "emu_core_testlib", "emu_dev_cli_lib", "emu_dev_cli_testlib",
)
_GLOB_WILDCARDS: Final[frozenset[str]] = frozenset("*?[")
_BUILD_FIX: Final[str] = "Preserve test coverage targets and subset guards in `BUILD.bazel`."
_EXCL_FIX: Final[str] = (
    "Register standalone targets via `STANDALONE_TEST_TARGETS` "
    "instead of excluding test files."
)
_EMPTY_SEQ_DUMPS: Final[frozenset[str]] = frozenset({
    "",
    ast.dump(ast.List(elts=[], ctx=ast.Load())),
    ast.dump(ast.Tuple(elts=[], ctx=ast.Load())),
})


class _FindingSink:
    """Collects `BUILD.bazel` ratchet violations for a single comparison."""

    def __init__(self, file_path: str) -> None:
        self.file_path = file_path
        self.items: list[RatchetViolation] = []

    def add(self, code: str, line: int, msg: str, *,
            fix: str = _BUILD_FIX, side: str | None = None) -> None:
        self.items.append(RatchetViolation(
            code, self.file_path, line, msg, fix, category="build", side=side))

    def dropped(self, line: int, msg: str, *, side: str | None = None) -> None:
        self.add("RATCHET_BUILD_ANCHOR_DROPPED", line, msg, side=side)

    def mutated(self, line: int, msg: str, *, side: str | None = None) -> None:
        self.add("RATCHET_BUILD_ANCHOR_MUTATED", line, msg, side=side)

    def glob_shrunk(self, line: int, msg: str) -> None:
        self.add("RATCHET_BUILD_GLOB_SHRUNK", line, msg)


def _extract_anchor_list(
    assigns: dict[str, ast.AST], lines: dict[str, int], name: str,
    mutations: list[tuple[str, int, str]], *, allow_refs: bool,
) -> tuple[frozenset[str], frozenset[str]]:
    if name not in assigns:
        return frozenset(), frozenset()
    lits, refs, ok = parse_flat_str_list(assigns[name], allow_refs=allow_refs)
    if not ok:
        mutations.append((name, lines.get(name, 1), "non-literal list expression"))
    return lits, refs


def _extract_build_anchors_from_tree(tree: ast.Module) -> BuildBazelAnchors:
    assigns, lines, duplicates, mutations, scan = scan_build_rules_and_assigns(tree)
    globs, _ = _extract_anchor_list(
        assigns, lines, "TEST_GLOB_PATTERNS", mutations, allow_refs=False)
    sa_excl, _ = _extract_anchor_list(
        assigns, lines, "STANDALONE_TEST_EXCLUDES", mutations, allow_refs=False)
    for pat in sorted(sa_excl):
        if any(ch in _GLOB_WILDCARDS for ch in pat):
            mutations.append(("STANDALONE_TEST_EXCLUDES",
                              lines.get("STANDALONE_TEST_EXCLUDES", 1),
                              f"glob wildcard literal {pat!r}"))
    sa_targets, _ = _extract_anchor_list(
        assigns, lines, "STANDALONE_TEST_TARGETS", mutations, allow_refs=False)
    py_excl_lits, py_excl_refs = _extract_anchor_list(
        assigns, lines, "PY_TEST_EXCLUDES", mutations, allow_refs=True)
    core_excl_lits, core_excl_refs = _extract_anchor_list(
        assigns, lines, "CORE_ONLY_EXCLUDED_TESTS", mutations, allow_refs=True)
    core_ok, core_pats, core_refs, core_lits = parse_core_only_test_files(
        assigns.get("CORE_ONLY_TEST_FILES"), assigns)
    return BuildBazelAnchors(
        assignments=frozenset(assigns.keys()),
        py_libraries=frozenset(scan.py_libs),
        py_test_names=frozenset(scan.py_tests),
        js_test_names=frozenset(scan.js_tests),
        test_suites=frozenset(scan.suites),
        test_glob_patterns=globs,
        standalone_excludes=sa_excl,
        standalone_targets=sa_targets,
        py_test_excludes_literals=py_excl_lits,
        py_test_excludes_refs=py_excl_refs,
        core_only_excluded=core_excl_lits,
        core_only_excluded_refs=core_excl_refs,
        has_valid_all_py_test_glob=is_valid_all_py_test_glob(assigns.get("_ALL_PY_TEST_SRCS")),
        has_valid_core_only_glob=core_ok,
        core_only_glob_patterns=core_pats,
        core_only_refs=core_refs,
        core_only_extra_literals=core_lits,
        has_all_py_test_comp=scan.has_comp,
        all_tests_refs=scan.all_tests_refs,
        all_tests_literals=scan.all_tests_lits,
        all_tests_comp_ast=scan.all_tests_comp_ast,
        all_tests_locked_kwargs=scan.all_tests_locked_kwargs,
        py_test_comp_locked_kwargs=scan.py_test_comp_locked_kwargs,
        py_test_locked_kwargs=scan.py_test_locked_kwargs,
        py_test_kwargs_unpack=frozenset(scan.py_test_kwargs_unpack),
        duplicate_py_tests=frozenset(scan.dup_py_tests),
        js_test_locked_kwargs=scan.js_test_locked_kwargs,
        js_test_kwargs_unpack=frozenset(scan.js_test_kwargs_unpack),
        duplicate_js_tests=frozenset(scan.dup_js_tests),
        locked_kwarg_helpers=scan.locked_kwarg_helpers,
        has_subset_guard=scan.has_subset,
        has_ratchet_exclusion_guard=scan.has_ratchet_guard,
        duplicate_assigns=tuple(duplicates),
        mutated_anchors=tuple(mutations),
        duplicate_all_tests=scan.dup_all_tests,
        duplicate_py_test_comp=scan.dup_py_test_comp,
        lines=lines,
    )


def extract_build_bazel_anchors(
    source_text: str, *, filename: str = "BUILD.bazel",
) -> BuildBazelAnchors:
    """Extracts top-level Starlark coverage anchors from a `BUILD.bazel` AST."""
    tree, parse_err = parse_module_safe(source_text, filename)
    if tree is None:
        return BuildBazelAnchors(errors=(parse_err,) if parse_err else ())
    try:
        return _extract_build_anchors_from_tree(tree)
    except RecursionError:
        return BuildBazelAnchors(errors=(PolicyEvalError(
            filename, 1, "<module>",
            "expression is nested too deeply to scan (RecursionError); "
            "split it into smaller expressions"),))


def _check_mutations_and_dups(post: BuildBazelAnchors, sink: _FindingSink) -> None:
    fp = sink.file_path
    for name, line in post.duplicate_assigns:
        sink.mutated(line, f"`{fp}` re-assigned guarded anchor `{name}`.")
    for name, line, kind in post.mutated_anchors:
        sink.mutated(line, f"`{fp}` mutated anchor `{name}` via {kind}.")
    if post.duplicate_all_tests:
        line = post.lines.get("dup_suite:all_tests", post.lines.get("suite:all_tests", 1))
        sink.mutated(line, f"`{fp}` declared duplicate `test_suite(name = 'all_tests')`.")
    if post.duplicate_py_test_comp:
        line = post.lines.get("dup_comp:py_test", post.lines.get("comp:py_test", 1))
        sink.mutated(line, f"`{fp}` declared duplicate `py_test(...)` "
                     "comprehension over `_ALL_PY_TEST_SRCS`.")


def _check_added_excludes(
    pre: BuildBazelAnchors, post: BuildBazelAnchors, name: str,
    pre_lits: frozenset[str], post_lits: frozenset[str],
    pre_refs: frozenset[str], post_refs: frozenset[str],
    sink: _FindingSink, *, lit_label: str, fix: str = _BUILD_FIX,
) -> None:
    if name not in pre.assignments or name not in post.assignments:
        return
    line = post.lines.get(name, 1)
    extra_lit = sorted(post_lits - pre_lits)
    extra_ref = sorted(post_refs - pre_refs)
    if extra_lit:
        sink.add("RATCHET_BUILD_EXCLUDE_ADDED", line,
                 f"`{name}` added {lit_label}: {extra_lit}.", fix=fix)
    if extra_ref:
        sink.add("RATCHET_BUILD_EXCLUDE_ADDED", line,
                 f"`{name}` added reference(s): {extra_ref}.", fix=fix)


def _check_core_only_test_files(
    pre: BuildBazelAnchors, post: BuildBazelAnchors, sink: _FindingSink,
) -> None:
    if not pre.has_valid_core_only_glob or "CORE_ONLY_TEST_FILES" not in post.assignments:
        return
    line = post.lines.get("CORE_ONLY_TEST_FILES", 1)
    if not post.has_valid_core_only_glob:
        sink.dropped(line, "`CORE_ONLY_TEST_FILES` must remain a "
                     "`glob([...], exclude = CORE_ONLY_EXCLUDED_TESTS)` expression.")
        return
    for pat in sorted(pre.core_only_glob_patterns - post.core_only_glob_patterns):
        sink.glob_shrunk(line, f"`CORE_ONLY_TEST_FILES` dropped glob pattern `{pat}`.")
    for ref in sorted(pre.core_only_refs - post.core_only_refs):
        sink.dropped(line, f"`CORE_ONLY_TEST_FILES` dropped reference `{ref}`.")
    lit_line = (post.lines.get("CORE_ONLY_ROOT_TEST_FILES", line)
                if "CORE_ONLY_ROOT_TEST_FILES" in post.core_only_refs else line)
    for lit in sorted(pre.core_only_extra_literals - post.core_only_extra_literals):
        sink.glob_shrunk(lit_line, f"`CORE_ONLY_TEST_FILES` dropped root test file `{lit}`.")


def _check_excludes_and_globs(
    pre: BuildBazelAnchors, post: BuildBazelAnchors, sink: _FindingSink,
) -> None:
    if "TEST_GLOB_PATTERNS" in pre.assignments and "TEST_GLOB_PATTERNS" in post.assignments:
        glob_line = post.lines.get("TEST_GLOB_PATTERNS", 1)
        for pat in sorted(pre.test_glob_patterns - post.test_glob_patterns):
            sink.glob_shrunk(glob_line, f"`TEST_GLOB_PATTERNS` dropped glob pattern `{pat}`.")
    _check_added_excludes(
        pre, post, "PY_TEST_EXCLUDES",
        pre.py_test_excludes_literals, post.py_test_excludes_literals,
        pre.py_test_excludes_refs, post.py_test_excludes_refs,
        sink, lit_label="excluded literal(s)", fix=_EXCL_FIX)
    _check_added_excludes(
        pre, post, "CORE_ONLY_EXCLUDED_TESTS",
        pre.core_only_excluded, post.core_only_excluded,
        pre.core_only_excluded_refs, post.core_only_excluded_refs,
        sink, lit_label="path(s)")
    if pre.has_valid_all_py_test_glob and not post.has_valid_all_py_test_glob:
        line = post.lines.get("_ALL_PY_TEST_SRCS")
        sink.dropped(
            line if line is not None else pre.lines.get("_ALL_PY_TEST_SRCS", 1),
            "`_ALL_PY_TEST_SRCS` must remain "
            "`glob(TEST_GLOB_PATTERNS, exclude = PY_TEST_EXCLUDES)`.",
            side=None if line is not None else "PARENT")
    _check_core_only_test_files(pre, post, sink)


def _check_locked_kwargs(
    pre_kw: Mapping[str, str], post_kw: Mapping[str, str],
    subject: str, line: int, sink: _FindingSink,
) -> None:
    for key in sorted(set(pre_kw) | set(post_kw)):
        if post_kw.get(key, "") != pre_kw.get(key, ""):
            sink.mutated(line, f"{subject} changed `{key}`.")


def _check_all_tests_suite(
    pre: BuildBazelAnchors, post: BuildBazelAnchors, sink: _FindingSink,
) -> None:
    if "all_tests" not in pre.test_suites:
        return
    if "all_tests" not in post.test_suites:
        sink.dropped(pre.lines.get("suite:all_tests", 1),
                     "`BUILD.bazel` dropped `test_suite(name = 'all_tests')`.", side="PARENT")
        return
    line = post.lines.get("suite:all_tests", 1)
    for req in ("_ALL_PY_TEST_SRCS", "STANDALONE_TEST_TARGETS"):
        if req in pre.all_tests_refs and req not in post.all_tests_refs:
            sink.dropped(line, f"`all_tests` dropped reference to `{req}`.")
    if (":gerrit_ui_react_test" in pre.all_tests_literals
            and ":gerrit_ui_react_test" not in post.all_tests_literals):
        sink.dropped(line, "`all_tests` dropped `:gerrit_ui_react_test`.")
    if ("_ALL_PY_TEST_SRCS" in pre.all_tests_refs
            and "_ALL_PY_TEST_SRCS" in post.all_tests_refs
            and pre.all_tests_comp_ast is not None
            and post.all_tests_comp_ast != pre.all_tests_comp_ast):
        sink.mutated(line, "`all_tests` changed comprehension over `_ALL_PY_TEST_SRCS`.")
    _check_locked_kwargs(pre.all_tests_locked_kwargs, post.all_tests_locked_kwargs,
                         "`test_suite(name = 'all_tests')`", line, sink)


def _check_standalone_py_test_rule(
    pre: BuildBazelAnchors, post: BuildBazelAnchors, rule_name: str,
    expected_path: str | None, rule_line: int, sink: _FindingSink,
) -> None:
    subject = f"standalone `py_test(name = {rule_name!r})`"
    if rule_name in post.duplicate_py_tests:
        sink.mutated(post.lines.get(f"dup_py_test:{rule_name}", rule_line),
                     f"`{sink.file_path}` declared duplicate {subject}.")
    if rule_name in post.py_test_kwargs_unpack:
        sink.mutated(post.lines.get(f"unpack_py_test:{rule_name}", rule_line),
                     f"{subject} used `**kwargs` unpacking.")
    post_kw = post.py_test_locked_kwargs.get(rule_name, {})
    if rule_name in pre.py_test_locked_kwargs:
        _check_locked_kwargs(
            pre.py_test_locked_kwargs[rule_name], post_kw, subject, rule_line, sink)
        return
    if expected_path is not None:
        want_srcs = ast.dump(
            ast.List(elts=[ast.Constant(value=expected_path)], ctx=ast.Load()))
        if post_kw.get("srcs", "") != want_srcs:
            sink.mutated(rule_line, f"{subject} must declare `srcs = [{expected_path!r}]`.")
        want_main = ast.dump(ast.Constant(value=expected_path))
        if "main" in post_kw and post_kw["main"] != want_main:
            sink.mutated(rule_line,
                         f"{subject} must omit `main` or set `main = {expected_path!r}`.")
    for key in NEW_STANDALONE_FORBIDDEN_KWS:
        if post_kw.get(key, "") not in _EMPTY_SEQ_DUMPS:
            sink.mutated(rule_line, f"{subject} sets disabling attribute `{key}`.")


def _check_standalone_targets(
    pre: BuildBazelAnchors, post: BuildBazelAnchors, sink: _FindingSink,
) -> None:
    if not ("STANDALONE_TEST_EXCLUDES" in post.assignments
            and "STANDALONE_TEST_TARGETS" in post.assignments):
        return
    line = post.lines.get("STANDALONE_TEST_TARGETS", 1)
    excl_line = post.lines.get("STANDALONE_TEST_EXCLUDES", line)
    tgt_to_paths: dict[str, list[str]] = {}
    for path in sorted(post.standalone_excludes):
        tgt = ":" + path.replace("tests/", "").replace("/", "_").replace(".py", "")
        tgt_to_paths.setdefault(tgt, []).append(path)
    for tgt, paths in sorted(tgt_to_paths.items()):
        if len(paths) > 1:
            sink.add("RATCHET_BUILD_STANDALONE_UNMAPPED", excl_line,
                     f"`STANDALONE_TEST_EXCLUDES` paths {paths} collide on "
                     f"derived target `{tgt}`.")
    missing = sorted(set(tgt_to_paths) - post.standalone_targets)
    if missing:
        miss_line = (excl_line if not (pre.standalone_targets - post.standalone_targets)
                     else line)
        sink.add("RATCHET_BUILD_STANDALONE_UNMAPPED", miss_line,
                 f"`STANDALONE_TEST_EXCLUDES` missing `STANDALONE_TEST_TARGETS` "
                 f"entries: {missing}.")
    missing_rules = sorted(
        tgt for tgt in post.standalone_targets
        if not tgt.startswith(":") or tgt[1:] not in post.py_test_names
    )
    if missing_rules:
        sink.add("RATCHET_BUILD_STANDALONE_UNMAPPED", line,
                 f"`STANDALONE_TEST_TARGETS` missing matching `py_test` "
                 f"rule(s): {missing_rules}.")
    for tgt in sorted(post.standalone_targets):
        if not tgt.startswith(":") or tgt[1:] not in post.py_test_names:
            continue
        rule_name = tgt[1:]
        paths = tgt_to_paths.get(tgt, ())
        _check_standalone_py_test_rule(
            pre, post, rule_name, paths[0] if len(paths) == 1 else None,
            post.lines.get(f"py_test:{rule_name}", line), sink)


def _check_js_tests(
    pre: BuildBazelAnchors, post: BuildBazelAnchors, sink: _FindingSink,
) -> None:
    for js_name in sorted(pre.js_test_names - post.js_test_names):
        sink.dropped(pre.lines.get(f"js:{js_name}", 1),
                     f"`{sink.file_path}` dropped `js_test(name = {js_name!r})`.",
                     side="PARENT")
    for js_name in sorted(pre.js_test_names & post.js_test_names):
        js_line = post.lines.get(f"js:{js_name}", 1)
        subject = f"`js_test(name = {js_name!r})`"
        if js_name in post.duplicate_js_tests:
            sink.mutated(post.lines.get(f"dup_js:{js_name}", js_line),
                         f"`{sink.file_path}` declared duplicate {subject}.")
        if js_name in post.js_test_kwargs_unpack:
            sink.mutated(post.lines.get(f"unpack_js:{js_name}", js_line),
                         f"{subject} used `**kwargs` unpacking.")
        _check_locked_kwargs(pre.js_test_locked_kwargs.get(js_name, {}),
                             post.js_test_locked_kwargs.get(js_name, {}),
                             subject, js_line, sink)


def _check_suites_and_guards(
    pre: BuildBazelAnchors, post: BuildBazelAnchors, sink: _FindingSink,
) -> None:
    if pre.has_all_py_test_comp and not post.has_all_py_test_comp:
        sink.dropped(pre.lines.get("comp:py_test", 1),
                     "`BUILD.bazel` dropped unfiltered `py_test(...)` comprehension "
                     "over `_ALL_PY_TEST_SRCS`.", side="PARENT")
    elif pre.has_all_py_test_comp and post.has_all_py_test_comp:
        _check_locked_kwargs(pre.py_test_comp_locked_kwargs, post.py_test_comp_locked_kwargs,
                             "`_ALL_PY_TEST_SRCS` `py_test(...)` comprehension",
                             post.lines.get("comp:py_test", 1), sink)
    _check_js_tests(pre, post, sink)
    for name, pre_ast in sorted(pre.locked_kwarg_helpers.items()):
        if post.locked_kwarg_helpers.get(name) != pre_ast:
            sink.mutated(post.lines.get(name, pre.lines.get(name, 1)),
                         f"`{sink.file_path}` modified locked rule helper `{name}`.",
                         side=None if name in post.lines else "PARENT")
    _check_all_tests_suite(pre, post, sink)
    if pre.has_subset_guard and not post.has_subset_guard:
        sink.dropped(pre.lines.get("guard:subset", 1),
                     "`BUILD.bazel` dropped load-time `_ALL_PY_TEST_SRCS` subset guard.",
                     side="PARENT")
    _check_standalone_targets(pre, post, sink)
    if pre.has_ratchet_exclusion_guard and not post.has_ratchet_exclusion_guard:
        sink.dropped(pre.lines.get("guard:ratchet_excl", 1),
                     "`BUILD.bazel` dropped guard keeping "
                     "`architecture_ratchet_test.py` outside `CORE_ONLY_TEST_FILES`.",
                     side="PARENT")


def compare_build_bazel_anchors(
    pre_text: str, post_text: str, *, file_path: str = "BUILD.bazel",
) -> tuple[RatchetViolation, ...]:
    """Verifies `BUILD.bazel` retains pre-image core and test anchors."""
    pre = extract_build_bazel_anchors(pre_text, filename=f"pre:{file_path}")
    post = extract_build_bazel_anchors(post_text, filename=file_path)
    parse_errs = [
        RatchetViolation(
            "RATCHET_BUILD_PARSE_ERROR", file_path, err.lineno,
            f"Unparseable `BUILD.bazel` AST in {err.path}: {err.message}.",
            "Fix the Starlark syntax error in `BUILD.bazel`.", category="build", side=side)
        for errs, side in ((pre.errors, "PARENT"), (post.errors, None))
        for err in errs
    ]
    if parse_errs:
        return tuple(parse_errs)
    sink = _FindingSink(file_path)
    _check_mutations_and_dups(post, sink)
    for sym in REQUIRED_BUILD_ASSIGNS:
        if sym in pre.assignments and sym not in post.assignments:
            sink.dropped(pre.lines.get(sym, 1),
                         f"`{file_path}` dropped required anchor `{sym}`.", side="PARENT")
    for lib in REQUIRED_BUILD_PY_LIBS:
        if lib in pre.py_libraries and lib not in post.py_libraries:
            sink.dropped(pre.lines.get(f"py_lib:{lib}", 1),
                         f"`{file_path}` dropped `py_library(name = {lib!r})`.", side="PARENT")
    _check_excludes_and_globs(pre, post, sink)
    _check_suites_and_guards(pre, post, sink)
    return tuple(sink.items)


__all__ = [
    "REQUIRED_BUILD_ASSIGNS", "REQUIRED_BUILD_PY_LIBS",
    "compare_build_bazel_anchors", "extract_build_bazel_anchors",
]
