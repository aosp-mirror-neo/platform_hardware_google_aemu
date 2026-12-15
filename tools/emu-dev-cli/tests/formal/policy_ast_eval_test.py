#!/usr/bin/env python3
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
"""1:1 unit tests for `policy_ast_types`, `policy_ast_fold`, `policy_ast_scan`,
`policy_ast_eval`, and `build_bazel_anchors`.
"""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path
import sys
import time
from types import MappingProxyType
import unittest
import warnings

from core import architecture_eval as ae
from core import architecture_policies as ap
from core.architecture_types import LayerImportPolicy
from core.architecture_validators import validate_pure_zero_io_module
from lib.formal import (
    build_bazel_anchors as bba,
    build_bazel_anchors_taint as bba_taint,
    policy_ast_eval as pae,
    policy_ast_fold as paf,
    policy_ast_types as pat,
)

REPO_ROOT: Path = Path(__file__).absolute().parents[2]


class PolicyAstTypesAndPurityTest(unittest.TestCase):
    """Tests shared immutable AST types, helpers, and pure zero-I/O markers."""

    def test_modules_pass_pure_zero_io_validator(self) -> None:
        for rel in (
            "src/core/architecture_types.py",
            "src/core/architecture_eval.py",
            "src/lib/formal/policy_ast_types.py",
            "src/lib/formal/policy_ast_fold.py",
            "src/lib/formal/policy_ast_scan_state.py",
            "src/lib/formal/policy_ast_immutability.py",
            "src/lib/formal/policy_ast_record_check.py",
            "src/lib/formal/policy_ast_scan.py",
            "src/lib/formal/policy_ast_eval.py",
            "src/lib/formal/build_bazel_anchors_taint_ast.py",
            "src/lib/formal/build_bazel_anchors_taint.py",
            "src/lib/formal/build_bazel_anchors_guards.py",
            "src/lib/formal/build_bazel_anchors_extract.py",
            "src/lib/formal/build_bazel_anchors.py",
        ):
            with self.subTest(rel=rel):
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertEqual(validate_pure_zero_io_module(src, rel), [])
                markers = pae.extract_module_ratchet_markers(src, filename=rel)
                self.assertTrue(markers.ok, markers.errors)
                self.assertTrue(markers.markers.pure_zero_io)

    def test_types_are_deep_frozen_and_serialize(self) -> None:
        rec = pat.PolicyRecordCall("Boundary", ["a"], {"x": 1})
        self.assertEqual(rec.args, ("a",))
        self.assertIsInstance(rec.kwargs, MappingProxyType)
        with self.assertRaises(FrozenInstanceError):
            rec.name = "other"  # type: ignore[misc]
        with self.assertRaises(TypeError):
            rec.kwargs["x"] = 2  # type: ignore[index]

        res = pat.AstEvalResult({"A": 1}, {"A": 2}, ())
        self.assertTrue(res.ok)
        self.assertIsInstance(res.values, MappingProxyType)
        err = pat.PolicyEvalError("f.py", 3, "X", "boom")
        bad = pat.AstEvalResult({}, {}, (err,))
        self.assertFalse(bad.ok)

        m_res = pat.ManifestAstResult({"RETIRED_PATHS": {"a.py"}}, {"RETIRED_PATHS": 5})
        self.assertTrue(m_res.ok)
        self.assertEqual(m_res.globs["RETIRED_PATHS"], frozenset({"a.py"}))
        self.assertFalse(pat.ManifestAstResult({}, {}, (err,)).ok)

        self.assertFalse(pat.BuildBazelAnchors(errors=(err,)).ok)
        self.assertTrue(pat.BuildBazelAnchors().ok)
        mutable_set = {"TEST_GLOB_PATTERNS"}
        anc_frozen = pat.BuildBazelAnchors(
            assignments=mutable_set,  # type: ignore[arg-type]
            py_libraries={"emu_core"},  # type: ignore[arg-type]
            py_test_names={"t1"},  # type: ignore[arg-type]
            js_test_names={"j1"},  # type: ignore[arg-type]
            test_suites={"all_tests"},  # type: ignore[arg-type]
            test_glob_patterns={"g"},  # type: ignore[arg-type]
            standalone_excludes={"e"},  # type: ignore[arg-type]
            standalone_targets={":t1"},  # type: ignore[arg-type]
            py_test_excludes_literals={"x"},  # type: ignore[arg-type]
            py_test_excludes_refs={"R"},  # type: ignore[arg-type]
            core_only_excluded={"c"},  # type: ignore[arg-type]
            core_only_excluded_refs={"CR"},  # type: ignore[arg-type]
            all_tests_refs={"AR"},  # type: ignore[arg-type]
            all_tests_literals={":j1"},  # type: ignore[arg-type]
        )
        mutable_set.add("MUTATED")
        self.assertIsInstance(anc_frozen.assignments, frozenset)
        self.assertNotIn("MUTATED", anc_frozen.assignments)
        self.assertIsInstance(anc_frozen.py_libraries, frozenset)
        self.assertIsInstance(anc_frozen.py_test_names, frozenset)
        self.assertIsInstance(anc_frozen.all_tests_literals, frozenset)

        mk = pae.MarkerExtractionResult(
            markers=pae.ModulePolicyMarkers(),
            lines={"__PURE_ZERO_IO__": 1},
        )
        self.assertTrue(mk.ok)
        self.assertEqual(mk.lines["__PURE_ZERO_IO__"], 1)

        viol = pat.RatchetViolation(
            "CODE", "f.py", 0, "msg", "fix", side="PARENT")
        d = viol.to_finding_dict()
        self.assertEqual(d["line"], 1)
        self.assertEqual(d["side"], "PARENT")
        d_no_side = pat.RatchetViolation("C", "f.py", 4, "m", "f").to_finding_dict()
        self.assertNotIn("side", d_no_side)

        snap = pat.RatchetDiffSnapshot({"a": "1"}, {"b": "2"}, {"a": "b"}, {"c"})
        self.assertIsInstance(snap.pre_texts, MappingProxyType)
        self.assertIsInstance(snap.deleted_paths, frozenset)

    def test_normalize_mount_prefixes_and_invert_renames(self) -> None:
        self.assertEqual(
            pat.normalize_tool_rel_path(
                "/./hardware/google/aemu/tools/emu-dev-cli/src/lib/测试_🚀_é.py"
            ),
            "src/lib/测试_🚀_é.py",
        )
        self.assertEqual(
            pat.normalize_tool_rel_path(r"tools\emu-dev-cli\BUILD.bazel"),
            "BUILD.bazel",
        )
        # Root repo BUILD.bazel under hardware/google/aemu/ must NOT alias emu-dev-cli BUILD.bazel.
        self.assertEqual(
            pat.normalize_tool_rel_path("hardware/google/aemu/BUILD.bazel"),
            "hardware/google/aemu/BUILD.bazel",
        )
        # Prefix-only dot-slash normalization preserves leading dot in `.tests/foo.py`.
        self.assertEqual(pat.normalize_posix_rel_path("./.tests/foo.py"), ".tests/foo.py")
        # Collapses interior `//`, `/./`, trailing `/`, bare `.` while preserving `..`.
        self.assertEqual(pat.normalize_posix_rel_path("."), "")
        self.assertEqual(pat.normalize_posix_rel_path("a//b/./c/"), "a/b/c")
        self.assertEqual(pat.normalize_posix_rel_path("a/../b"), "a/../b")
        self.assertEqual(
            pat.strip_tool_mount_prefix(
                "tools/emu-dev-cli//src/core/architecture_policies.py",
                "tools/emu-dev-cli/",
            ),
            "src/core/architecture_policies.py",
        )
        # Prefix without trailing `/` does not leak leading `/` or match sibling dirs.
        self.assertEqual(
            pat.strip_tool_mount_prefix(
                "tools/emu-dev-cli/src/a.py", "tools/emu-dev-cli"),
            "src/a.py",
        )
        self.assertIsNone(
            pat.strip_tool_mount_prefix(
                "tools/emu-dev-cli-fork/src/a.py", "tools/emu-dev-cli"))
        # Empty prefix MUST NOT alias `tools/emu-dev-cli/...` to bare path.
        self.assertEqual(
            pat.strip_tool_mount_prefix(
                "tools/emu-dev-cli/src/core/architecture_policies.py", ""),
            "tools/emu-dev-cli/src/core/architecture_policies.py",
        )
        self.assertEqual(
            pat.strip_tool_mount_prefix(
                "hardware/google/aemu/BUILD.bazel",
                "hardware/google/aemu/tools/emu-dev-cli/",
            ),
            None,
        )
        old_to_new, new_to_old = pat.invert_renames({
            "tools/emu-dev-cli/a.py": "tools/emu-dev-cli/b.py",
            "same.py": "same.py",
            "": "x.py",
        })
        self.assertEqual(old_to_new, {"a.py": "b.py"})
        self.assertEqual(new_to_old, {"b.py": "a.py"})
        # Colliding normalized renames fail closed (excluded from both dicts).
        dup_new_o, dup_new_n = pat.invert_renames({
            "src/a.py": "src/c.py",
            "src/b.py": "./src/c.py",
            "src/ok.py": "src/moved.py",
        })
        self.assertEqual(dup_new_o, {"src/ok.py": "src/moved.py"})
        self.assertEqual(dup_new_n, {"src/moved.py": "src/ok.py"})
        dup_old_o, dup_old_n = pat.invert_renames({
            "src/a.py": "src/b.py",
            "./src/a.py": "src/c.py",
            "src/ok.py": "src/moved.py",
        })
        self.assertEqual(dup_old_o, {"src/ok.py": "src/moved.py"})
        self.assertEqual(dup_old_n, {"src/moved.py": "src/ok.py"})
        # Cross-mount rename rejected when mount_prefix is specified.
        cross_o, cross_n = pat.invert_renames(
            {"tools/emu-dev-cli/src/a.py": "other/pkg/a.py"},
            mount_prefix="tools/emu-dev-cli/",
        )
        self.assertEqual(cross_o, {})
        self.assertEqual(cross_n, {})

    def test_is_production_python_path_matches_bazel_exclusions(self) -> None:
        self.assertTrue(pat.is_production_python_path("src/lib/a.py"))
        self.assertTrue(pat.is_production_python_path("src/lib/testing/helper.py"))
        self.assertTrue(pat.is_production_python_path("src/lib/foo_tests.py"))
        self.assertTrue(pat.is_production_python_path("src/lib/foo_unittest.py"))
        self.assertTrue(pat.is_production_python_path("src/lib/Upper.PY"))
        self.assertFalse(pat.is_production_python_path("tests/foo_test.py"))
        self.assertFalse(pat.is_production_python_path("src/lib/foo_test.py"))
        self.assertFalse(pat.is_production_python_path("src/lib/test_foo.py"))
        self.assertFalse(pat.is_production_python_path("workflows/tests/foo.py"))
        self.assertFalse(pat.is_production_python_path("workflows//tests/helper.py"))
        self.assertFalse(pat.is_production_python_path("src/lib/notes.md"))

    def test_parse_module_safe_handles_syntax_and_nul_bytes(self) -> None:
        tree, err = pat.parse_module_safe("X = 1\n", "ok.py")
        self.assertIsNotNone(tree)
        self.assertIsNone(err)
        # Legacy invalid escape sequences must NOT emit or fail under -W error.
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            tree_esc, err_esc = pat.parse_module_safe(
                'PAT = "\\d\\("\n', "esc.py")
        self.assertIsNotNone(tree_esc)
        self.assertIsNone(err_esc)
        tree, err = pat.parse_module_safe("X = (\n", "bad.py")
        self.assertIsNone(tree)
        self.assertIsNotNone(err)
        self.assertEqual(err.path, "bad.py")
        tree, err = pat.parse_module_safe("X = 1\x00\n", "nul.py")
        self.assertIsNone(tree)
        self.assertIsNotNone(err)


class PolicyAstEvalTest(unittest.TestCase):
    """Tests constant AST folding, mutations, validation, and parity."""

    def test_extracts_live_architecture_policies_and_core_parity(self) -> None:
        src = (REPO_ROOT / "src/core/architecture_policies.py").read_text(
            encoding="utf-8")
        res = pae.extract_policy_bindings(
            src,
            filename="src/core/architecture_policies.py",
            target_names=pat.ARCH_POLICY_TARGET_NAMES,
            strict_statements=True,
        )
        self.assertTrue(res.ok, res.errors)
        core_spec = ae.extract_literal_ratchet_spec(
            src,
            filename="src/core/architecture_policies.py",
            target_names=pat.ARCH_POLICY_TARGET_NAMES,
        )
        for name in sorted(pat.ARCH_POLICY_TARGET_NAMES):
            with self.subTest(binding=name):
                self.assertIn(name, res.values)
                self.assertEqual(res.values[name], getattr(ap, name))
                self.assertEqual(res.values[name], core_spec[name])
        # Shared constants stay canonical across core and formal layers.
        self.assertIs(pat.MARKER_BINDING_NAMES, ae.MARKER_BINDING_NAMES)
        self.assertEqual(pat.MAX_AST_EVAL_DEPTH, ae.MAX_POLICY_AST_DEPTH)

    def test_supported_literals_and_constructors(self) -> None:
        src = """
from types import MappingProxyType
import types
S_NONE: object = None
S_INT = +5
S_NEG = -3
S_FLT = -1.5
S_BOOL = True
S_STR = "测试_🚀_é"
T_EMPTY = tuple()
T_VAL = tuple([1, 2])
L_EMPTY = list()
L_VAL = list((3, 4))
F_EMPTY = frozenset()
F_VAL = frozenset({S_STR, "x"})
SET_EMPTY = set()
SET_VAL = set(["a", "b"])
SET_LIT = {"p", "q"}
D_EMPTY = dict()
D_PAIRS = dict([("k1", 1), ("k2", 2)])
D_MAP = dict({"k3": 3}, k4=4)
D_KW = dict(foo="bar")
MP_DIRECT = MappingProxyType({"m": 1})
MP_QUAL = types.MappingProxyType({"n": 2})
POL = LayerImportPolicy(
    policy_id="demo",
    path_prefixes=("src/x/",),
    exact_paths=frozenset({"x.py"}),
    allowed_top_level=frozenset({"core"}),
)
REC = ProtectedPackageBoundary(included_subtree_globs=("src/core/**",))
_ignored = unknown_call()
helper_lower = compute()
"""
        res = pae.extract_policy_bindings(src, filename="sample.py")
        self.assertTrue(res.ok, res.errors)
        v = res.values
        self.assertIsNone(v["S_NONE"])
        self.assertEqual(v["S_INT"], 5)
        self.assertEqual(v["S_NEG"], -3)
        self.assertEqual(v["S_FLT"], -1.5)
        self.assertIs(v["S_BOOL"], True)
        self.assertEqual(v["T_EMPTY"], ())
        self.assertEqual(v["T_VAL"], (1, 2))
        self.assertEqual(v["L_EMPTY"], ())
        self.assertEqual(v["L_VAL"], (3, 4))
        self.assertEqual(v["F_EMPTY"], frozenset())
        self.assertEqual(v["F_VAL"], frozenset({"测试_🚀_é", "x"}))
        self.assertEqual(v["SET_EMPTY"], frozenset())
        self.assertEqual(v["SET_VAL"], frozenset({"a", "b"}))
        self.assertEqual(v["SET_LIT"], frozenset({"p", "q"}))
        self.assertEqual(v["D_EMPTY"], MappingProxyType({}))
        self.assertEqual(v["D_PAIRS"], MappingProxyType({"k1": 1, "k2": 2}))
        self.assertEqual(v["D_MAP"], MappingProxyType({"k3": 3, "k4": 4}))
        self.assertEqual(v["D_KW"], MappingProxyType({"foo": "bar"}))
        self.assertEqual(v["MP_DIRECT"], MappingProxyType({"m": 1}))
        self.assertEqual(v["MP_QUAL"], MappingProxyType({"n": 2}))
        self.assertIsInstance(v["POL"], LayerImportPolicy)
        self.assertEqual(v["POL"].policy_id, "demo")
        self.assertIsInstance(v["REC"], pat.PolicyRecordCall)
        self.assertEqual(
            v["REC"].kwargs["included_subtree_globs"], ("src/core/**",))

    def test_rejects_dynamic_and_unsafe_ast_expressions(self) -> None:
        bad_cases = [
            "X = unknown_fn(1)\n",
            "X = unknown_name\n",
            "X = [i for i in (1, 2)]\n",
            "X = 1 + 2\n",
            "X = b'raw'\n",
            "X = -True\n",
            "X = +\"abc\"\n",
            "X = frozenset('abc')\n",
            "X = frozenset([1], [2])\n",
            "X = frozenset(a=1)\n",
            "X = frozenset(*[[1]])\n",
            "X = frozenset(**{})\n",
            "X = frozenset({{}: 1})\n",
            "X = set([{}])\n",
            "X = {**{'a': 1}}\n",
            "X = {'a': 1, 'a': 2}\n",
            "X = {{'k': 1}: 2}\n",
            "X = dict(1, 2)\n",
            "X = dict(123)\n",
            "X = dict([('only_one',)])\n",
            "X = dict([('a', 1), ('a', 2)])\n",
            "X = dict([({'u': 1}, 1)])\n",
            "X = dict({'a': 1}, a=2)\n",
            "X = dict(**{'a': 1})\n",
            "X = MappingProxyType()\n",
            "X = MappingProxyType([1])\n",
            "X = MappingProxyType({'a': 1}, k=2)\n",
            "X = LayerImportPolicy(bogus_kw=1)\n",
            "X = 1\nX = 2\n",
            "X = Y = 1\n",
            "X, Y = (1, 2)\n",
            "[*X] = [1, 2]\n",
            "X['k'] = 9\n",
            "X += 1\n",
            "del X\n",
            "if True:\n    X = 1\n",
            "if True:\n    X: int = 1\n",
            "if True:\n    X += 1\n",
            "if True:\n    del X\n",
            "try:\n    pass\nexcept Exception:\n    X = 1\n",
            "match 1:\n    case 1:\n        X = 1\n",
            "X = (\n",
        ]
        for code in bad_cases:
            with self.subTest(code=code.strip()):
                res = pae.extract_policy_bindings(code, target_names={"X"})
                self.assertFalse(res.ok)

    def test_rejects_rebinding_aliasing_shadowing_and_mutation_bypasses(self) -> None:
        bypass_cases = [
            ("paren_annassign", "(X): int = 2\n"),
            ("subscript_annassign", "X = {'a': 1}\nX['a']: int = 2\n"),
            ("stale_env_eviction", "BASE = {'a': 1}\nBASE = compute()\nX = BASE\n"),
            ("helper_update_mutation",
             "BASE = {'a': 1}\nX = MappingProxyType(BASE)\nBASE.update({'b': 9})\n"),
            ("target_clear_mutation", "X = {'a': 1}\nX.clear()\n"),
            ("walrus_expr", "X = 1\n_ = (X := 99)\n"),
            ("for_target", "for X in (1,):\n    pass\n"),
            ("with_as_target", "with ctx() as X:\n    pass\n"),
            ("except_as_target", "try:\n    pass\nexcept Exception as X:\n    pass\n"),
            ("match_capture", "match 1:\n    case X:\n        pass\n"),
            ("import_alias_target", "import os as X\n"),
            ("from_import_alias_target", "from os import path as X\n"),
            ("wildcard_import", "from evil import *\nX = 1\n"),
            ("shadow_mapping_proxy_import",
             "from evil import MappingProxyType\nX = MappingProxyType({'a': 1})\n"),
            ("shadow_layer_policy_import",
             "from evil import LayerImportPolicy\nX = LayerImportPolicy(policy_id='p')\n"),
            ("shadow_frozenset_def", "def frozenset(v):\n    return ()\nX = frozenset(['a'])\n"),
            ("shadow_types_alias", "import evil as types\nX = types.MappingProxyType({'a': 1})\n"),
            ("function_global_X", "X = 1\ndef f():\n    global X\n    X = 9\n"),
            ("globals_call", "X = 1\nglobals()['X'] = 2\n"),
            ("exec_call", "X = 1\nexec('X = 2')\n"),
            ("setattr_call", "X = 1\nsetattr(m, 'X', 2)\n"),
        ]
        for label, code in bypass_cases:
            with self.subTest(label=label):
                res = pae.extract_policy_bindings(code, target_names={"X"})
                self.assertFalse(res.ok, f"Bypass slipped through: {label}")

    def test_rejects_malformed_layer_import_policy_fields_without_crash(self) -> None:
        bad_policies = [
            "X = LayerImportPolicy()\n",
            "X = LayerImportPolicy(policy_id=123)\n",
            "X = LayerImportPolicy(policy_id='p', path_prefixes='src/lib/')\n",
            "X = LayerImportPolicy(policy_id='p', path_prefixes=(1,))\n",
            "X = LayerImportPolicy(policy_id='p', allow_stdlib='yes')\n",
            "X = LayerImportPolicy(policy_id='p', allow_empty_until_present=1)\n",
            "X = LayerImportPolicy(policy_id='p', min_matched_files='5')\n",
            "X = LayerImportPolicy(policy_id='p', min_matched_files=True)\n",
            "X = LayerImportPolicy(policy_id='p', scoped_optional_top_level=None)\n",
            "X = LayerImportPolicy(policy_id='p', scoped_dotted_allowlists={1: ('a',)})\n",
            "X = LayerImportPolicy(policy_id='p', scoped_dotted_allowlists={'lib': 'lib.a'})\n",
            "X = LayerImportPolicy(policy_id='p', derive_self_dotted_package=None)\n",
        ]
        for code in bad_policies:
            with self.subTest(code=code.strip()):
                res = pae.extract_policy_bindings(code, target_names={"X"})
                self.assertFalse(res.ok)
                with self.assertRaises(ValueError):
                    ae.extract_literal_ratchet_spec(code, target_names={"X"})

    def test_strict_statements_blocks_top_level_calls_and_defs(self) -> None:
        ok = "from types import MappingProxyType\n'doc'\nX = MappingProxyType({'a': 1})\n"
        self.assertTrue(
            pae.extract_policy_bindings(ok, target_names={"X"}, strict_statements=True).ok
        )
        bad = "def helper():\n    pass\nX = 1\n"
        res = pae.extract_policy_bindings(bad, target_names={"X"}, strict_statements=True)
        self.assertFalse(res.ok)

    def test_manifest_class_definition_does_not_self_shadow(self) -> None:
        src = (
            "class ProtectedPackageBoundary:\n"
            "    pass\n"
            "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(\n"
            "    included_subtree_globs=('src/core/**',),\n"
            ")\n"
        )
        res = pae.extract_manifest_globs(src)
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(
            res.globs["VERIFIER_SELF_MODIFICATION_GLOBS"],
            frozenset({"src/core/**"}),
        )

    def test_recursion_depth_cap_fails_closed(self) -> None:
        node = ast.parse("(" * 70 + "1" + ",)" * 70, mode="eval").body
        with self.assertRaises(paf.AstNodeEvalError):
            paf.eval_policy_node(node, {}, frozenset())

    def test_ignores_function_local_shadowing(self) -> None:
        src = "X = 1\ndef f():\n    X = 99\n    return X\n"
        res = pae.extract_policy_bindings(src, target_names={"X"})
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.values["X"], 1)

    def test_non_target_dynamic_binding_is_skipped(self) -> None:
        src = "OTHER = compute()\nTARGET = frozenset({'ok'})\n"
        res = pae.extract_policy_bindings(src, target_names={"TARGET"})
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.values["TARGET"], frozenset({"ok"}))

    def test_extract_module_ratchet_markers_valid_and_invalid(self) -> None:
        valid = (
            "__PURE_ZERO_IO__: bool = True\n"
            "__GATE_CLOSURE_ENTRYPOINT__ = True\n"
            "__FORBIDDEN_DOTTED_IMPORTS__ = ('lib.b', 'lib.a', 'lib.a')\n"
        )
        m = pae.extract_module_ratchet_markers(valid, filename="m.py")
        self.assertTrue(m.ok, m.errors)
        self.assertTrue(m.markers.pure_zero_io)
        self.assertTrue(m.markers.gate_closure_entrypoint)
        self.assertEqual(
            m.markers.forbidden_dotted_imports, ("lib.a", "lib.b"))

        for bad in (
            "__PURE_ZERO_IO__ = 'yes'\n",
            "__GATE_CLOSURE_ENTRYPOINT__ = 1\n",
            "__FORBIDDEN_DOTTED_IMPORTS__ = 'not_seq'\n",
            "__FORBIDDEN_DOTTED_IMPORTS__ = (1, 2)\n",
            "if True:\n    __PURE_ZERO_IO__ = False\n",
            "def (\n",
        ):
            with self.subTest(bad=bad.strip()):
                out = pae.extract_module_ratchet_markers(bad, filename="bad.py")
                self.assertFalse(out.ok)

    def test_extract_manifest_globs_variants_and_errors(self) -> None:
        src = """
RETIRED_PATHS = frozenset({"src/lib/old.py"})
BASE_GATE_CLOSURE_ENTRYPOINTS = ("src/lib/formal/stage0_ratchet_checks.py",)
PROTECTED_GUARD_TEST_GLOBS = ["tests/core/architecture_ratchet_test.py"]
VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(
    included_subtree_globs=("src/core/**", "src/lib/formal/**"),
)
"""
        res = pae.extract_manifest_globs(src)
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.globs["RETIRED_PATHS"], frozenset({"src/lib/old.py"}))
        self.assertEqual(
            res.globs["VERIFIER_SELF_MODIFICATION_GLOBS"],
            frozenset({"src/core/**", "src/lib/formal/**"}),
        )
        positional = (
            "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary("
            "('src/core/**',))\n"
        )
        self.assertEqual(
            pae.extract_manifest_globs(positional).globs[
                "VERIFIER_SELF_MODIFICATION_GLOBS"],
            frozenset({"src/core/**"}),
        )
        as_map = (
            "VERIFIER_SELF_MODIFICATION_GLOBS = "
            "{'included_subtree_globs': ('a/**',)}\n"
        )
        self.assertEqual(
            pae.extract_manifest_globs(as_map).globs[
                "VERIFIER_SELF_MODIFICATION_GLOBS"],
            frozenset({"a/**"}),
        )
        self.assertFalse(
            pae.extract_manifest_globs("RETIRED_PATHS = 123\n").ok)
        self.assertFalse(
            pae.extract_manifest_globs("RETIRED_PATHS = (1, 2)\n").ok)
        # `None` inside glob tuple must fail closed (not be conflated with sentinel).
        none_res = pae.extract_manifest_globs(
            "RETIRED_PATHS = ('src/a.py', None)\n")
        self.assertFalse(none_res.ok)
        self.assertIn("NoneType", none_res.errors[0].message)

    def test_scanner_hardening_lambda_aliases_compile_slots_and_imports(
        self,
    ) -> None:
        # `re.compile(...)` MUST NOT trigger false-positive dynamic call errors.
        re_src = (
            "import re\n"
            "__PURE_ZERO_IO__ = True\n"
            "PAT = re.compile(r'hello')\n"
        )
        m_re = pae.extract_module_ratchet_markers(re_src, filename="ok_re.py")
        self.assertTrue(m_re.ok, m_re.errors)

        # Unrelated ALL_CAPS helpers sharing a mutated ref MUST NOT error when
        # only `MARKER_BINDING_NAMES` are targeted.
        unrelated_src = (
            "__PURE_ZERO_IO__ = True\n"
            "HELPER = ('a',)\n"
            "OTHER_CONST = HELPER\n"
            "if True:\n"
            "    HELPER = ('b',)\n"
        )
        self.assertTrue(
            pae.extract_module_ratchet_markers(unrelated_src).ok)

        # Stale `env_deps` cleared when non-target binding is rebound cleanly.
        rebind_src = (
            "A = ('x',)\n"
            "B = A\n"
            "B = ('y',)\n"
            "TARGET = ('ok',)\n"
            "if True:\n"
            "    A = ('z',)\n"
        )
        self.assertTrue(
            pae.extract_policy_bindings(rebind_src, target_names={"TARGET"}).ok)

        # Wildcard import rejected unconditionally (even targets=None, strict=False).
        self.assertFalse(
            pae.extract_policy_bindings("from evil import *\nX = 1\n").ok)

        # Unaliased `from evil import ProtectedPackageBoundary` is shadowed.
        evil_rec = (
            "from evil import ProtectedPackageBoundary\n"
            "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(\n"
            "    included_subtree_globs=('src/core/**',),\n"
            ")\n"
        )
        self.assertFalse(pae.extract_manifest_globs(evil_rec).ok)

        # Canonical origin passes.
        ok_rec = (
            "from lib.formal.manifest import ProtectedPackageBoundary\n"
            "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(\n"
            "    included_subtree_globs=('src/core/**',),\n"
            ")\n"
        )
        self.assertTrue(pae.extract_manifest_globs(ok_rec).ok)

        # Non-strict & strict bypass cases rejected.
        bypasses = [
            ("builtins_compile", "import builtins\nbuiltins.compile('1', 'f', 'eval')\nX = 1\n"),
            ("builtins_alias_eval", "import builtins as bi\nbi.eval('1')\nX = 1\n"),
            ("from_builtins_compile",
             "from builtins import compile as c\nc('1', 'f', 'eval')\nX = 1\n"),
            ("lambda_globals", "_ = (lambda: globals().update(X=2))()\nX = 1\n"),
            ("lambda_walrus_default", "_ = (lambda a=(X := 2): a)()\n"),
            ("alias_clear", "BASE = {'a': 1}\nALIAS = BASE\nX = BASE\nALIAS.clear()\n"),
            ("lower_alias_clear", "BASE = {'a': 1}\nalias = BASE\nX = BASE\nalias.clear()\n"),
            ("nested_subscript_clear", "BASE = {'in': {'a': 1}}\nX = BASE\nBASE['in'].clear()\n"),
            ("dunder_setitem", "BASE = {'a': 1}\nX = BASE\nBASE.__setitem__('a', 9)\n"),
            ("unbound_dict_clear", "BASE = {'a': 1}\nX = BASE\ndict.clear(BASE)\n"),
            ("unbound_builtins_dict",
             "import builtins as bi\nBASE = {'a': 1}\nX = BASE\nbi.dict.clear(BASE)\n"),
            ("ann_exec", "Y: exec('X = 2') = 1\nX = 1\n"),
            ("bare_ann_exec", "Y: exec('X = 2')\nX = 1\n"),
            ("func_default_walrus", "def f(a=(X := False)):\n    return a\n"),
            ("func_decorator_exec", "@exec('X = 2')\ndef f():\n    pass\nX = 1\n"),
            ("func_ann_exec", "def f(a: exec('X=2')) -> eval('1'):\n    pass\nX = 1\n"),
            ("class_base_exec", "class C(exec('X=2')):\n    pass\nX = 1\n"),
            ("class_body_globals", "class C:\n    globals()['X'] = False\nX = True\n"),
            ("class_body_base_clear", "BASE = {'a': 1}\nX = BASE\nclass C:\n    BASE.clear()\n"),
            ("except_type_exec", "try:\n    pass\nexcept eval('Exception'):\n    pass\nX = 1\n"),
            ("match_guard_exec", "match 1:\n    case _ if exec('X=2'):\n        pass\nX = 1\n"),
            ("assert_msg_exec", "assert True, exec('X=2')\nX = 1\n"),
            ("raise_exec", "raise eval('ValueError()')\nX = 1\n"),
            ("types_attr_shadow",
             "import types\ntypes.MappingProxyType = dict\nX = types.MappingProxyType({'a': 1})\n"),
            ("alias_func_globals", "f = globals\n_ = f().__setitem__('X', 2)\nX = 1\n"),
            ("dunder_dict_update",
             "import sys\n_ = sys.modules[__name__].__dict__.update(X=2)\nX = 1\n"),
        ]
        for label, code in bypasses:
            with self.subTest(label=label):
                res = pae.extract_policy_bindings(code, target_names={"X"})
                self.assertFalse(res.ok, f"Bypass slipped through: {label}")

        # Strict mode rejects non-literal non-target single bindings.
        for label, code in (
            ("strict_lower_call", "_ = unknown_call()\nX = 1\n"),
            ("strict_other_const", "OTHER = compute()\nX = 1\n"),
            ("strict_sys_dict",
             "import sys\n_ = sys.modules[__name__].__dict__.update(X=2)\nX = 1\n"),
            ("strict_globals_alias", "f = globals\n_ = f().__setitem__('X', 2)\nX = 1\n"),
        ):
            with self.subTest(label=label):
                res = pae.extract_policy_bindings(
                    code, target_names={"X"}, strict_statements=True)
                self.assertFalse(res.ok, f"Strict bypass slipped: {label}")

        if sys.version_info >= (3, 11):
            trystar = "try:\n    pass\nexcept* ValueError as X:\n    pass\n"
            self.assertFalse(
                pae.extract_policy_bindings(trystar, target_names={"X"}).ok)
        if sys.version_info >= (3, 12):
            ta = "type X = int\n"
            self.assertFalse(
                pae.extract_policy_bindings(ta, target_names={"X"}).ok)


_SAMPLE_BUILD_BAZEL = '''
js_test(name = "gerrit_ui_react_test", entry_point = "run_tests.js")
py_library(name = "emu_core", srcs = [])
py_library(name = "emu_core_testlib", srcs = [])
py_library(name = "emu_dev_cli_lib", srcs = [])
py_library(name = "emu_dev_cli_testlib", srcs = [])
TEST_GLOB_PATTERNS = [
    "tests/**/*_test.py",
    "tests/**/test_*.py",
]
STANDALONE_TEST_EXCLUDES = [
    "tests/core/emu_core_import_test.py",
]
STANDALONE_TEST_TARGETS = [
    ":core_emu_core_import_test",
]
PY_TEST_EXCLUDES = [
    "tests/testlib/**",
] + STANDALONE_TEST_EXCLUDES
_ALL_PY_TEST_SRCS = glob(TEST_GLOB_PATTERNS, exclude = PY_TEST_EXCLUDES)
CORE_ONLY_EXCLUDED_TESTS = [
    "tests/core/architecture_ratchet_test.py",
    "tests/core/emu_core_import_test.py",
]
CORE_ONLY_TEST_FILES = glob(["tests/core/**/*_test.py"], exclude = CORE_ONLY_EXCLUDED_TESTS)
[
    fail("entry not in _ALL_PY_TEST_SRCS")
    for label, paths in [("CORE_ONLY_TEST_FILES", CORE_ONLY_TEST_FILES)]
    for path in paths
    if path not in _ALL_PY_TEST_SRCS
]
[
    fail("architecture_ratchet_test.py must stay outside CORE_ONLY_TEST_FILES")
    for path in CORE_ONLY_TEST_FILES
    if path == "tests/core/architecture_ratchet_test.py"
]
py_test(
    name = "core_emu_core_import_test",
    srcs = ["tests/core/emu_core_import_test.py"],
)
[
    py_test(name = f, srcs = [f])
    for f in _ALL_PY_TEST_SRCS
]
test_suite(
    name = "all_tests",
    tests = [
        ":" + f for f in _ALL_PY_TEST_SRCS
    ] + STANDALONE_TEST_TARGETS + [
        ":gerrit_ui_react_test",
    ],
)
'''


class BuildBazelAnchorsTest(unittest.TestCase):
    """Tests Starlark AST anchor extraction and monotonic comparison."""

    def _live_build_source(self) -> str:
        live_path = REPO_ROOT / "BUILD.bazel"
        self.assertTrue(
            live_path.is_file(),
            f"Expected BUILD.bazel runfile data at {live_path}",
        )
        return live_path.read_text(encoding="utf-8")

    def test_live_build_bazel_anchors_roundtrip(self) -> None:
        src = self._live_build_source()
        anc = bba.extract_build_bazel_anchors(src, filename="BUILD.bazel")
        self.assertTrue(anc.ok, anc.errors)
        self.assertTrue(anc.has_valid_all_py_test_glob)
        self.assertTrue(anc.has_all_py_test_comp)
        self.assertTrue(anc.has_subset_guard)
        self.assertTrue(anc.has_ratchet_exclusion_guard)
        for lib in bba.REQUIRED_BUILD_PY_LIBS:
            with self.subTest(lib=lib):
                self.assertIn(lib, anc.py_libraries)
        self.assertIn("all_tests", anc.test_suites)
        self.assertIn("gerrit_ui_react_test", anc.js_test_names)
        self.assertIn(":gerrit_ui_react_test", anc.all_tests_literals)
        self.assertEqual(bba.compare_build_bazel_anchors(src, src), ())

    def test_detects_syntax_error_and_dropped_anchors(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        self.assertFalse(
            bba.extract_build_bazel_anchors("def (\n", filename="BUILD").ok)
        errs = bba.compare_build_bazel_anchors(live, "broken = [\n")
        self.assertEqual([e.code for e in errs], ["RATCHET_BUILD_PARSE_ERROR"])

        cases = [
            ("drop_glob", live.replace('"tests/**/test_*.py",', ""),
             "RATCHET_BUILD_GLOB_SHRUNK"),
            ("add_exclude", live.replace(
                '"tests/testlib/**",', '"tests/testlib/**", "tests/formal/**",'),
             "RATCHET_BUILD_EXCLUDE_ADDED"),
            ("add_exclude_ref", live.replace(
                "+ STANDALONE_TEST_EXCLUDES",
                "+ STANDALONE_TEST_EXCLUDES + _HIDDEN_EXCLUDES"),
             "RATCHET_BUILD_EXCLUDE_ADDED"),
            ("add_core_only_excl", live.replace(
                '"tests/core/emu_core_import_test.py",',
                '"tests/core/emu_core_import_test.py", "tests/core/extra_test.py",'),
             "RATCHET_BUILD_EXCLUDE_ADDED"),
            ("drop_lib", live.replace(
                'name = "emu_core_testlib",', 'name = "other",'),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("unmapped_standalone", live.replace(
                '":core_emu_core_import_test",', ""),
             "RATCHET_BUILD_STANDALONE_UNMAPPED"),
            ("drop_js_ref", live.replace('        ":gerrit_ui_react_test",\n', ""),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("drop_both_js_and_ref", live.replace(
                'js_test(name = "gerrit_ui_react_test", entry_point = "run_tests.js")\n',
                "").replace('        ":gerrit_ui_react_test",\n', ""),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("clear_all_py_test_srcs", live.replace(
                "_ALL_PY_TEST_SRCS = glob(TEST_GLOB_PATTERNS, exclude = PY_TEST_EXCLUDES)",
                "_ALL_PY_TEST_SRCS = []"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("filter_py_test_comp", live.replace(
                "for f in _ALL_PY_TEST_SRCS\n]",
                "for f in _ALL_PY_TEST_SRCS if False\n]"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("duplicate_assign", live + '\nPY_TEST_EXCLUDES = ["tests/**"]\n',
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("augassign_exclude", live + '\nPY_TEST_EXCLUDES += ["tests/**"]\n',
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("duplicate_all_tests", live + '\ntest_suite(name = "all_tests", tests = [])\n',
             "RATCHET_BUILD_ANCHOR_MUTATED"),
        ]
        for label, mutated, expected_code in cases:
            with self.subTest(label=label):
                codes = {v.code for v in bba.compare_build_bazel_anchors(live, mutated)}
                self.assertIn(expected_code, codes)

    def test_dead_function_wrapped_guards_do_not_satisfy_anchors(self) -> None:
        dead = (
            'def _dead():\n'
            '    py_library(name = "emu_core", srcs = [])\n'
            '    [py_test(name = f, srcs = [f]) for f in _ALL_PY_TEST_SRCS]\n'
            '    [fail("not in _ALL_PY_TEST_SRCS") for f in CORE_ONLY_TEST_FILES]\n'
            '    [fail("ratchet") for path in CORE_ONLY_TEST_FILES '
            'if path == "tests/core/architecture_ratchet_test.py"]\n'
            '    test_suite(name = "all_tests", tests = [])\n'
        )
        anc = bba.extract_build_bazel_anchors(dead)
        self.assertNotIn("emu_core", anc.py_libraries)
        self.assertFalse(anc.has_all_py_test_comp)
        self.assertFalse(anc.has_subset_guard)
        self.assertFalse(anc.has_ratchet_exclusion_guard)
        self.assertNotIn("all_tests", anc.test_suites)

    def test_minimal_post_reports_exact_dropped_anchor_messages(self) -> None:
        minimal_post = (
            'TEST_GLOB_PATTERNS = ["tests/**/*_test.py", "tests/**/test_*.py"]\n'
            'STANDALONE_TEST_EXCLUDES = []\n'
            'STANDALONE_TEST_TARGETS = []\n'
            'PY_TEST_EXCLUDES = ["tests/testlib/**"]\n'
            'CORE_ONLY_TEST_FILES = []\n'
            'CORE_ONLY_EXCLUDED_TESTS = []\n'
        )
        dropped = bba.compare_build_bazel_anchors(_SAMPLE_BUILD_BAZEL, minimal_post)
        codes = {v.code for v in dropped}
        self.assertEqual(codes, {"RATCHET_BUILD_ANCHOR_DROPPED"})
        msgs = "\n".join(v.message for v in dropped)
        for token in (
            "emu_core",
            "emu_core_testlib",
            "emu_dev_cli_lib",
            "emu_dev_cli_testlib",
            "gerrit_ui_react_test",
            "_ALL_PY_TEST_SRCS",
            "all_tests",
        ):
            with self.subTest(token=token):
                self.assertIn(token, msgs)

    def test_noop_def_assert_test_srcs_subset_does_not_satisfy_guard(
        self,
    ) -> None:
        stub = (
            "def _assert_test_srcs_subset(a, b):\n    pass\n"
            "_assert_test_srcs_subset(CORE_ONLY_TEST_FILES, _ALL_PY_TEST_SRCS)\n"
        )
        self.assertFalse(bba.extract_build_bazel_anchors(stub).has_subset_guard)

    def test_hardened_anchor_bypass_regressions_and_parent_side(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        # Bare `all_tests = ...` variable must not collide with
        # `test_suite(name = "all_tests")`.
        with_var = 'all_tests = ["a"]\n' + live
        anc_var = bba.extract_build_bazel_anchors(with_var)
        self.assertFalse(anc_var.duplicate_all_tests)
        self.assertIn("_ALL_PY_TEST_SRCS", anc_var.all_tests_refs)
        self.assertIn(":gerrit_ui_react_test", anc_var.all_tests_literals)
        self.assertEqual(bba.compare_build_bazel_anchors(live, with_var), ())

        # Multi-generator py_test comp or empty `srcs = []` fails `has_all_py_test_comp`.
        bypasses = [
            ("multi_gen_empty_comp", live.replace(
                "for f in _ALL_PY_TEST_SRCS\n]",
                "for _ in [] for f in _ALL_PY_TEST_SRCS\n]"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("empty_srcs_comp", live.replace("srcs = [f]", "srcs = []"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("subscript_write", live + '\nTEST_GLOB_PATTERNS[0] = "x"\n',
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("tuple_assign", live + '\nPY_TEST_EXCLUDES, _ = ([], [])\n',
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("chained_assign", live + '\nPY_TEST_EXCLUDES = OTHER = []\n',
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("expr_wrapped_append", live + '\n_ = PY_TEST_EXCLUDES.append("tests/**")\n',
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("comp_wrapped_extend", live + '\n[PY_TEST_EXCLUDES.extend(["t"]) for _ in [1]]\n',
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("load_shadow_glob", 'load(":fake.bzl", "glob")\n' + live,
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("load_shadow_fail", 'load(":fake.bzl", "fail")\n' + live,
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("load_shadow_py_test", 'load(":fake.bzl", "py_test")\n' + live,
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("load_shadow_anchor", 'load(":fake.bzl", "PY_TEST_EXCLUDES")\n' + live,
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("vacuous_subset_false", live.replace(
                "if path not in _ALL_PY_TEST_SRCS",
                "if False and path not in _ALL_PY_TEST_SRCS"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("vacuous_ratchet_empty", live.replace(
                "for path in CORE_ONLY_TEST_FILES",
                "for _ in [] for path in CORE_ONLY_TEST_FILES"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("sliced_glob_patterns", live.replace(
                'TEST_GLOB_PATTERNS = [\n    "tests/**/*_test.py",\n    "tests/**/test_*.py",\n]',
                'TEST_GLOB_PATTERNS = ["tests/**/*_test.py"][:0]'),
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("sliced_str_exclude", live.replace(
                '"tests/testlib/**",',
                '"tests/testlib/**"[:6] + "tests/testlib/**"[14:],'),
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("standalone_ref_hide", live.replace(
                '"tests/core/emu_core_import_test.py",\n]',
                '"tests/core/emu_core_import_test.py",\n] + _HIDE'),
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("standalone_wildcard", live.replace(
                '"tests/core/emu_core_import_test.py",',
                '"tests/formal/**",'),
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("standalone_missing_rule", live.replace(
                'name = "core_emu_core_import_test",',
                'name = "renamed_target",'),
             "RATCHET_BUILD_STANDALONE_UNMAPPED"),
            ("all_tests_added_false_filter", live.replace(
                '":" + f for f in _ALL_PY_TEST_SRCS',
                '":" + f for f in _ALL_PY_TEST_SRCS if False'),
             "RATCHET_BUILD_ANCHOR_MUTATED"),
            ("py_test_comp_kwargs_unpack", live.replace(
                "py_test(name = f, srcs = [f])",
                "py_test(name = f, srcs = [f], **_EXTRA)"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
        ]
        for label, mutated, expected_code in bypasses:
            with self.subTest(label=label):
                errs = bba.compare_build_bazel_anchors(live, mutated)
                self.assertIn(expected_code, {e.code for e in errs}, errs)

        # AugAssign operator reports actual operator (`*=`, not hardcoded `+=`).
        mul_errs = bba.compare_build_bazel_anchors(
            live, live + "\nTEST_GLOB_PATTERNS *= 0\n")
        self.assertTrue(any("*=" in e.message for e in mul_errs), mul_errs)

        # Pre-image errors and dropped rules emit `side="PARENT"` + exact lines.
        pre_parse_errs = bba.compare_build_bazel_anchors("broken = [\n", live)
        self.assertEqual(pre_parse_errs[0].side, "PARENT")
        drop_lib = bba.compare_build_bazel_anchors(
            live, live.replace('py_library(name = "emu_dev_cli_lib", srcs = [])\n', ""))
        self.assertEqual(len(drop_lib), 1)
        self.assertEqual(drop_lib[0].side, "PARENT")
        self.assertGreater(drop_lib[0].line, 1)
        drop_js = bba.compare_build_bazel_anchors(
            live,
            live.replace(
                'js_test(name = "gerrit_ui_react_test", entry_point = "run_tests.js")\n',
                ""),
        )
        self.assertEqual(drop_js[0].side, "PARENT")
        drop_suite = bba.compare_build_bazel_anchors(
            live,
            'TEST_GLOB_PATTERNS = ["tests/**/*_test.py", "tests/**/test_*.py"]\n'
            'STANDALONE_TEST_EXCLUDES = []\n'
            'STANDALONE_TEST_TARGETS = []\n'
            'PY_TEST_EXCLUDES = ["tests/testlib/**"]\n'
            'CORE_ONLY_EXCLUDED_TESTS = []\n',
        )
        for v in drop_suite:
            self.assertEqual(v.side, "PARENT", v)

    def test_live_build_filter_tags_and_compat_mutations_detected(self) -> None:
        real_live = self._live_build_source()
        mutations = [
            ("all_tests_narrowed_filter", real_live.replace(
                'if "benchmark" not in f',
                'if "benchmark" not in f and "formal" not in f'),
             "`all_tests` changed comprehension"),
            ("all_tests_false_filter", real_live.replace(
                'if "benchmark" not in f', "if False"),
             "`all_tests` changed comprehension"),
            ("py_test_comp_tags_widened", real_live.replace(
                'tags = ["manual"] if "benchmark" in f else [],',
                'tags = ["manual"] if ("benchmark" in f or "formal" in f) else [],'),
             "`tags`"),
            ("py_test_comp_compat_added", real_live.replace(
                'tags = ["manual"] if "benchmark" in f else [],',
                'tags = ["manual"] if "benchmark" in f else [],\n'
                '        target_compatible_with = _NOT_WINDOWS,'),
             "`target_compatible_with`"),
        ]
        for label, mutated, expected_msg in mutations:
            with self.subTest(label=label):
                self.assertNotEqual(mutated, real_live)
                errs = bba.compare_build_bazel_anchors(real_live, mutated)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED"
                        and expected_msg in e.message for e in errs),
                    errs,
                )

    def test_anchor_lock_bypasses_detected(self) -> None:
        base = (
            '[\n'
            '    py_test(\n'
            '        name = f.replace(".py", ""),\n'
            '        srcs = [f],\n'
            '        main = f,\n'
            '        tags = ["manual"] if "bench" in f else [],\n'
            '    )\n'
            '    for f in _ALL_PY_TEST_SRCS\n'
            ']\n'
            'test_suite(\n'
            '    name = "all_tests",\n'
            '    tests = [":" + f for f in _ALL_PY_TEST_SRCS if "bench" not in f]\n'
            '    + STANDALONE_TEST_TARGETS + [":gerrit_ui_react_test"],\n'
            ')\n'
        )
        cases = [
            ("all_tests_filter_narrowed", base.replace(
                'if "bench" not in f', 'if "bench" not in f and "formal" not in f'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "`all_tests` changed comprehension"),
            ("all_tests_elt_replaced", base.replace(
                '":" + f', '":core_emu_core_import_test" if "formal" in f else ":" + f'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "`all_tests` changed comprehension"),
            ("all_tests_tags_added", base.replace(
                'name = "all_tests",', 'name = "all_tests",\n    tags = ["nonexistent"],'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "`tags`"),
            ("all_tests_compat_added", base.replace(
                'name = "all_tests",',
                'name = "all_tests",\n    target_compatible_with = ["@platforms//:incompatible"],'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "`target_compatible_with`"),
            ("all_tests_kwargs_unpack", base.replace(
                'name = "all_tests",', 'name = "all_tests",\n    **_EXTRA,'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "**kwargs"),
            ("all_tests_sliced_standalone_ref", base.replace(
                "+ STANDALONE_TEST_TARGETS", "+ STANDALONE_TEST_TARGETS[:0]"),
             "RATCHET_BUILD_ANCHOR_DROPPED", "STANDALONE_TEST_TARGETS"),
            ("all_tests_dead_branch_literal", base.replace(
                '+ [":gerrit_ui_react_test"]',
                '+ ([":gerrit_ui_react_test"] if False else [])'),
             "RATCHET_BUILD_ANCHOR_DROPPED", ":gerrit_ui_react_test"),
            ("py_test_comp_tags_widened", base.replace(
                'tags = ["manual"] if "bench" in f else [],',
                'tags = ["manual"] if ("bench" in f or "formal" in f) else [],'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "`tags`"),
            ("py_test_comp_compat_added", base.replace(
                'tags = ["manual"] if "bench" in f else [],',
                'tags = ["manual"] if "bench" in f else [],\n'
                '        target_compatible_with = ["@platforms//:incompatible"],'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "`target_compatible_with`"),
            ("py_test_comp_main_redirected", base.replace(
                'main = f,', 'main = "tests/testlib/__init__.py",'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "`main`"),
            ("py_test_comp_extra_srcs", base.replace(
                'srcs = [f],', 'srcs = [f, "tests/testlib/__init__.py"],'),
             "RATCHET_BUILD_ANCHOR_DROPPED", "unfiltered `py_test(...)`"),
            ("py_test_comp_name_mutated", base.replace(
                'name = f.replace(".py", ""),',
                'name = "disabled_" + f.replace(".py", ""),'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "`name`"),
            ("py_test_comp_args_added", base.replace(
                'main = f,', 'main = f,\n        args = ["-k", "none"],'),
             "RATCHET_BUILD_ANCHOR_MUTATED", "`args`"),
            ("duplicate_py_test_comp_decoy", base.replace(
                'tags = ["manual"] if "bench" in f else [],',
                'tags = ["manual"],') +
             '[py_test(name = "decoy_" + f, srcs = [f], main = f, '
             'tags = ["manual"] if "bench" in f else []) for f in _ALL_PY_TEST_SRCS]\n',
             "RATCHET_BUILD_ANCHOR_MUTATED", "duplicate `py_test(...)`"),
            ("assigned_and_decoy_py_test_comp", base.replace(
                "[\n    py_test(", "_ = [\n    py_test(") +
             '[py_test(name = "decoy_" + f, srcs = [f], main = f, '
             'tags = ["manual"] if "bench" in f else []) for f in _ALL_PY_TEST_SRCS]\n',
             "RATCHET_BUILD_ANCHOR_MUTATED", "duplicate `py_test(...)`"),
            ("filtered_and_decoy_py_test_comp", base.replace(
                "for f in _ALL_PY_TEST_SRCS", "for f in _ALL_PY_TEST_SRCS if True") +
             '[py_test(name = "decoy_" + f, srcs = [f], main = f, '
             'tags = ["manual"] if "bench" in f else []) for f in _ALL_PY_TEST_SRCS]\n',
             "RATCHET_BUILD_ANCHOR_MUTATED", "duplicate `py_test(...)`"),
        ]
        for label, mutated, expected_code, expected_msg in cases:
            with self.subTest(label=label):
                self.assertNotEqual(mutated, base)
                errs = bba.compare_build_bazel_anchors(base, mutated)
                self.assertTrue(
                    any(e.code == expected_code and expected_msg in e.message
                        for e in errs),
                    errs,
                )

    def test_deep_ast_fails_closed_while_add_chain_stays_iterative(self) -> None:
        base = (
            '[\n'
            '    py_test(\n'
            '        name = f.replace(".py", ""),\n'
            '        srcs = [f],\n'
            '        tags = ["manual"] if "bench" in f else [],\n'
            '    )\n'
            '    for f in _ALL_PY_TEST_SRCS\n'
            ']\n'
            'test_suite(\n'
            '    name = "all_tests",\n'
            '    tests = [":" + f for f in _ALL_PY_TEST_SRCS if "bench" not in f],\n'
            ')\n'
        )
        deep_sum = " + ".join(["[]"] * 2000)
        deep_chain_src = base.replace(
            '[":" + f for f in _ALL_PY_TEST_SRCS if "bench" not in f]',
            f'[":" + f for f in _ALL_PY_TEST_SRCS if "bench" not in f] + {deep_sum}')
        self.assertEqual(bba.compare_build_bazel_anchors(base, deep_chain_src), ())
        for label, deep_src in (
            ("deep_py_test_tags", base.replace(
                'tags = ["manual"] if "bench" in f else [],',
                f"tags = {deep_sum},")),
            ("deep_all_tests_comp", base.replace(
                'if "bench" not in f',
                f'if "bench" not in f and ({deep_sum})')),
        ):
            with self.subTest(label=label):
                errs = bba.compare_build_bazel_anchors(base, deep_src)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_PARSE_ERROR"
                        and "nested too deeply" in e.message for e in errs),
                    errs,
                )

    def test_all_tests_dropped_refs_detected(self) -> None:
        pre = (
            'test_suite(name = "all_tests", tests = [t for t in _ALL_PY_TEST_SRCS] '
            "+ STANDALONE_TEST_TARGETS)\n"
        )
        post = 'test_suite(name = "all_tests", tests = [])\n'
        errs = bba.compare_build_bazel_anchors(pre, post)
        self.assertEqual(
            [e.code for e in errs],
            ["RATCHET_BUILD_ANCHOR_DROPPED", "RATCHET_BUILD_ANCHOR_DROPPED"],
        )

    def test_dropped_test_glob_patterns_emits_no_spurious_glob_shrunk(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        dropped = live.replace(
            'TEST_GLOB_PATTERNS = [\n'
            '    "tests/**/*_test.py",\n'
            '    "tests/**/test_*.py",\n'
            ']\n',
            "",
        )
        errs = bba.compare_build_bazel_anchors(live, dropped)
        self.assertEqual([e.code for e in errs], ["RATCHET_BUILD_ANCHOR_DROPPED"])
        self.assertEqual(errs[0].side, "PARENT")

    def test_standalone_py_test_locked_attributes_and_new_rules(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        mutations = [
            ("standalone_tags_manual", live.replace(
                'srcs = ["tests/core/emu_core_import_test.py"],',
                'srcs = ["tests/core/emu_core_import_test.py"],\n'
                '    tags = ["manual"],'),
             "`tags`"),
            ("standalone_compat_added", live.replace(
                'srcs = ["tests/core/emu_core_import_test.py"],',
                'srcs = ["tests/core/emu_core_import_test.py"],\n'
                '    target_compatible_with = ["@platforms//:incompatible"],'),
             "`target_compatible_with`"),
            ("standalone_srcs_emptied", live.replace(
                'srcs = ["tests/core/emu_core_import_test.py"],',
                "srcs = [],"),
             "`srcs`"),
            ("standalone_args_added", live.replace(
                'srcs = ["tests/core/emu_core_import_test.py"],',
                'srcs = ["tests/core/emu_core_import_test.py"],\n'
                '    args = ["-k", "none"],'),
             "`args`"),
            ("standalone_kwargs_unpack", live.replace(
                'srcs = ["tests/core/emu_core_import_test.py"],',
                'srcs = ["tests/core/emu_core_import_test.py"],\n'
                "    **_EXTRA,"),
             "**kwargs"),
        ]
        for label, mutated, token in mutations:
            with self.subTest(label=label):
                errs = bba.compare_build_bazel_anchors(live, mutated)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED"
                        and token in e.message for e in errs),
                    errs,
                )
        # Newly added standalone test with valid srcs passes; disabling tags fails.
        added_ok = (
            live.replace(
                '"tests/core/emu_core_import_test.py",',
                '"tests/core/emu_core_import_test.py",\n'
                '    "tests/formal/new_standalone_test.py",',
                1,
            )
            .replace(
                '":core_emu_core_import_test",',
                '":core_emu_core_import_test",\n'
                '    ":formal_new_standalone_test",',
                1,
            )
            + 'py_test(name = "formal_new_standalone_test", '
            'srcs = ["tests/formal/new_standalone_test.py"])\n'
        )
        self.assertEqual(bba.compare_build_bazel_anchors(live, added_ok), ())
        added_bad_tags = added_ok.replace(
            'srcs = ["tests/formal/new_standalone_test.py"])',
            'srcs = ["tests/formal/new_standalone_test.py"], tags = ["manual"])',
        )
        errs_bad = bba.compare_build_bazel_anchors(live, added_bad_tags)
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" and "`tags`" in e.message
                for e in errs_bad),
            errs_bad,
        )
        added_ok_main = added_ok.replace(
            'srcs = ["tests/formal/new_standalone_test.py"])',
            'srcs = ["tests/formal/new_standalone_test.py"], '
            'main = "tests/formal/new_standalone_test.py")',
        )
        self.assertEqual(bba.compare_build_bazel_anchors(live, added_ok_main), ())
        added_bad_main = added_ok.replace(
            'srcs = ["tests/formal/new_standalone_test.py"])',
            'srcs = ["tests/formal/new_standalone_test.py"], '
            'main = "tests/testlib/__init__.py")',
        )
        errs_main = bba.compare_build_bazel_anchors(live, added_bad_main)
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" and "`main`" in e.message
                for e in errs_main),
            errs_main,
        )
        # js_test disabling kwargs, **kwargs unpacking, and duplicate declarations fail closed.
        js_orig = 'js_test(name = "gerrit_ui_react_test", entry_point = "run_tests.js")'
        js_mutations = (
            ("js_tags_manual", live.replace(
                js_orig,
                'js_test(name = "gerrit_ui_react_test", entry_point = "run_tests.js", '
                'tags = ["manual"])'),
             "`tags`"),
            ("js_compat_incompat", live.replace(
                js_orig,
                'js_test(name = "gerrit_ui_react_test", entry_point = "run_tests.js", '
                'target_compatible_with = ["@platforms//:incompatible"])'),
             "`target_compatible_with`"),
            ("js_entry_point", live.replace(
                js_orig,
                'js_test(name = "gerrit_ui_react_test", entry_point = "noop.js")'),
             "`entry_point`"),
            ("js_kwargs_unpack", live.replace(
                js_orig,
                'js_test(name = "gerrit_ui_react_test", entry_point = "run_tests.js", **_DISABLE)'),
             "**kwargs"),
            ("js_duplicate", live + f"\n{js_orig}\n", "duplicate"),
        )
        for label, mutated, token in js_mutations:
            with self.subTest(js_case=label):
                self.assertNotEqual(mutated, live)
                j_errs = bba.compare_build_bazel_anchors(live, mutated)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" and token in e.message
                        for e in j_errs),
                    j_errs,
                )
        # Colliding derived target names in STANDALONE_TEST_EXCLUDES fail closed.
        colliding = live.replace(
            '"tests/core/emu_core_import_test.py",',
            '"tests/core/emu_core_import_test.py",\n'
            '    "tests/core_emu_core_import_test.py",',
            1,
        )
        errs_col = bba.compare_build_bazel_anchors(live, colliding)
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_STANDALONE_UNMAPPED"
                and "collide" in e.message for e in errs_col),
            errs_col,
        )

    def test_core_only_test_files_rhs_and_guard_hardening(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        real_live = self._live_build_source()
        cases = [
            ("empty_core_only", live, live.replace(
                'CORE_ONLY_TEST_FILES = glob(["tests/core/**/*_test.py"], '
                'exclude = CORE_ONLY_EXCLUDED_TESTS)',
                "CORE_ONLY_TEST_FILES = []"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("shrink_core_only_glob", real_live, real_live.replace(
                '        "tests/clients/**/test_*.py",\n', ""),
             "RATCHET_BUILD_GLOB_SHRUNK"),
            ("drop_core_only_root_ref", real_live, real_live.replace(
                ") + CORE_ONLY_ROOT_TEST_FILES", ")"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("drop_core_only_root_entry", real_live, real_live.replace(
                '    "tests/oauth_test.py",\n', ""),
             "RATCHET_BUILD_GLOB_SHRUNK"),
            ("negated_tautology_subset", live, live.replace(
                "if path not in _ALL_PY_TEST_SRCS",
                "if not (path not in _ALL_PY_TEST_SRCS or True)"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("negated_tautology_ratchet", live, live.replace(
                'if path == "tests/core/architecture_ratchet_test.py"',
                'if not (path == "tests/core/architecture_ratchet_test.py" or True)'),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("sliced_core_only_subset_table", live, live.replace(
                '("CORE_ONLY_TEST_FILES", CORE_ONLY_TEST_FILES)',
                '("CORE_ONLY_TEST_FILES", CORE_ONLY_TEST_FILES[:0])'),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("sliced_paths_subset_iter", live, live.replace(
                "for path in paths", "for path in paths[:0]"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
            ("sliced_core_only_ratchet_iter", live, live.replace(
                "for path in CORE_ONLY_TEST_FILES",
                "for path in CORE_ONLY_TEST_FILES[:0]"),
             "RATCHET_BUILD_ANCHOR_DROPPED"),
        ]
        for label, pre_s, post_s, expected_code in cases:
            with self.subTest(label=label):
                self.assertNotEqual(pre_s, post_s)
                errs = bba.compare_build_bazel_anchors(pre_s, post_s)
                self.assertIn(expected_code, {e.code for e in errs}, errs)

    def test_alias_based_list_mutations_detected(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        alias_cases = (
            ("alias_append",
             '_ALIAS = PY_TEST_EXCLUDES\n_ALIAS.append("tests/foo_test.py")\n'),
            ("alias_subscript_write",
             '_ALIAS = PY_TEST_EXCLUDES\n_ALIAS[0] = "tests/foo_test.py"\n'),
            ("alias_remove_srcs",
             '_ALIAS = _ALL_PY_TEST_SRCS\n_ALIAS.remove("tests/foo_test.py")\n'),
            ("alias_chained_extend",
             '_A = PY_TEST_EXCLUDES\n_B = _A\n_B.extend(["tests/foo_test.py"])\n'),
            ("alias_augassign",
             '_ALIAS = PY_TEST_EXCLUDES\n_ALIAS += ["tests/foo_test.py"]\n'),
            ("alias_unpack_clear",
             '(_A,) = (PY_TEST_EXCLUDES,)\n_A.clear()\n'),
            ("comp_target_append",
             '[_A.append("tests/foo_test.py") for _A in [PY_TEST_EXCLUDES]]\n'),
            ("nested_container_alias",
             '_W = [PY_TEST_EXCLUDES]\n_W[0].append("tests/foo_test.py")\n'),
            ("core_only_root_clear",
             'CORE_ONLY_ROOT_TEST_FILES = ["tests/oauth_test.py"]\n'
             "CORE_ONLY_ROOT_TEST_FILES.clear()\n"),
            ("tuple_subscript_write",
             '_ALIAS = PY_TEST_EXCLUDES\n_ALIAS[0], _ = ("tests/formal/**", 0)\n'),
            ("nested_tuple_unpack",
             '((_A,),) = ((PY_TEST_EXCLUDES,),)\n_A.append("tests/formal/**")\n'),
            ("inline_list_subscript_append",
             '_ = [PY_TEST_EXCLUDES][0].append("tests/formal/**")\n'),
            ("ifexp_alias_append",
             '_A = PY_TEST_EXCLUDES if True else []\n_A.append("tests/formal/**")\n'),
            ("dict_get_alias_append",
             '_A = {"k": PY_TEST_EXCLUDES}.get("k")\n_A.append("tests/formal/**")\n'),
            ("bound_method_append",
             '_M = PY_TEST_EXCLUDES.append\n_M("tests/formal/**")\n'),
            ("getattr_append",
             '_ = getattr(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("box_subscript_store_append",
             '_BOX = [None]\n_BOX[0] = PY_TEST_EXCLUDES\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("box_append_store_append",
             '_BOX = []\n_BOX.append(PY_TEST_EXCLUDES)\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("box_augassign_store_append",
             '_BOX = []\n_BOX += [PY_TEST_EXCLUDES]\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("aliased_getattr_append",
             '_G = getattr\n_ = _G(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("indexed_getattr_append",
             '_ = [getattr][0](PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("call_rooted_augassign",
             '{"k": [PY_TEST_EXCLUDES]}.get("k")[0] += ["tests/formal/**"]\n'),
        )
        for label, suffix in alias_cases:
            with self.subTest(label=label):
                errs = bba.compare_build_bazel_anchors(live, live + "\n" + suffix)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" for e in errs),
                    errs,
                )

    def test_guard_comprehension_target_shadowing_rejected(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        cases = (
            ("shadow_all_srcs_g0", live.replace(
                "for label, paths in", "for label, _ALL_PY_TEST_SRCS in"
            ).replace("for path in paths", "for path in _ALL_PY_TEST_SRCS")),
            ("shadow_all_srcs_g1", live.replace(
                "for path in paths\n    if path not in _ALL_PY_TEST_SRCS",
                "for _ALL_PY_TEST_SRCS in paths\n"
                "    if _ALL_PY_TEST_SRCS not in _ALL_PY_TEST_SRCS")),
            ("shadow_fail_g0", live.replace(
                'fail("entry not in _ALL_PY_TEST_SRCS")\n'
                '    for label, paths in [("CORE_ONLY_TEST_FILES", CORE_ONLY_TEST_FILES)]',
                'fail("noop")\n'
                '    for fail, paths in [(str, CORE_ONLY_TEST_FILES)]')),
            ("shadow_all_srcs_single", live.replace(
                '[\n'
                '    fail("entry not in _ALL_PY_TEST_SRCS")\n'
                '    for label, paths in [("CORE_ONLY_TEST_FILES", CORE_ONLY_TEST_FILES)]\n'
                '    for path in paths\n'
                '    if path not in _ALL_PY_TEST_SRCS\n'
                ']',
                '[fail("x") for _ALL_PY_TEST_SRCS in CORE_ONLY_TEST_FILES '
                'if _ALL_PY_TEST_SRCS not in _ALL_PY_TEST_SRCS]')),
        )
        for label, mutated in cases:
            with self.subTest(label=label):
                self.assertNotEqual(mutated, live)
                errs = bba.compare_build_bazel_anchors(live, mutated)
                self.assertIn("RATCHET_BUILD_ANCHOR_DROPPED", {e.code for e in errs}, errs)

    def _assert_mutated_suffixes(
        self, base: str, cases: tuple[tuple[str, str], ...],
    ) -> None:
        for label, suffix in cases:
            with self.subTest(case=label):
                errs = bba.compare_build_bazel_anchors(base, base + "\n" + suffix)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" for e in errs),
                    errs,
                )

    def test_locked_rule_kwarg_helpers_and_live_comp_guards(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        real_live = self._live_build_source()
        helper_changed = real_live.replace(
            '"//conditions:default": [],',
            '"//conditions:default": ["@platforms//:incompatible"],',
            1,
        )
        self.assertNotEqual(helper_changed, real_live)
        errs = bba.compare_build_bazel_anchors(real_live, helper_changed)
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" for e in errs), errs)
        select_expr = (
            'select({"@platforms//os:windows": ["@platforms//:incompatible"], '
            '"//conditions:default": []})'
        )
        helper_decl = f"_NOT_WINDOWS = {select_expr}\n"
        helper_base = helper_decl + live.replace(
            'js_test(name = "gerrit_ui_react_test", entry_point = "run_tests.js")',
            'js_test(name = "gerrit_ui_react_test", entry_point = "run_tests.js", '
            'target_compatible_with = _NOT_WINDOWS)',
        )
        self.assertEqual(bba.compare_build_bazel_anchors(helper_base, helper_base), ())
        for label, mutated in (
            ("helper_rebound", helper_base.replace(
                select_expr, '["@platforms//:incompatible"]')),
            ("helper_mutated",
             helper_base + '\n_NOT_WINDOWS.append("@platforms//:incompatible")\n'),
        ):
            with self.subTest(helper_case=label):
                h_errs = bba.compare_build_bazel_anchors(helper_base, mutated)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" for e in h_errs),
                    h_errs,
                )
        del_helper = helper_base.replace(helper_decl, "")
        del_errs = bba.compare_build_bazel_anchors(helper_base, del_helper)
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" and e.side == "PARENT"
                for e in del_errs),
            del_errs,
        )
        self._assert_mutated_suffixes(live, (
            ("load_shadow_select", 'load(":evil.bzl", "select")\n'),
            ("assign_shadow_select",
             'select = lambda x: ["@platforms//:incompatible"]\n'),
        ))
        for label, needle, repl in (
            ("py_test_comp_deps_weakened",
             '] if f in CORE_ONLY_TEST_FILES else [\n            ":emu_dev_cli_lib",',
             '] if False else [\n            ":emu_dev_cli_lib",'),
            ("py_test_comp_imports_weakened",
             '] if f in CORE_ONLY_TEST_FILES else [\n            "src",',
             '] if False else [\n            "src",'),
        ):
            with self.subTest(comp_guard=label):
                mut = real_live.replace(needle, repl, 1)
                self.assertNotEqual(mut, real_live)
                c_errs = bba.compare_build_bazel_anchors(real_live, mut)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" for e in c_errs),
                    c_errs,
                )

    def test_taint_graph_aliases_bound_mutators_swaps_and_lambdas(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        self._assert_mutated_suffixes(live, (
            ("delayed_container_alias",
             '_BOX = []\n_ALIAS = _BOX\n_BOX.append(PY_TEST_EXCLUDES)\n'
             '_ALIAS[0].append("tests/formal/**")\n'),
            ("bound_mutator_on_untainted_box",
             '_BOX = []\n_APP = _BOX.append\n_APP(PY_TEST_EXCLUDES)\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("single_stmt_taint_then_mutate",
             '_BOX = []\n'
             '_ = [_BOX.append(PY_TEST_EXCLUDES), _BOX[0].append("tests/formal/**")]\n'),
            ("lambda_inline_mutate",
             '_ = (lambda xs: xs.append("tests/formal/**"))(PY_TEST_EXCLUDES)\n'),
            ("lambda_named_mutate",
             '_F = lambda xs: xs.append("tests/formal/**")\n_F(PY_TEST_EXCLUDES)\n'),
            ("subscript_bound_mutator_store",
             '_BOX = []\n_L = [None]\n_L[0] = _BOX.append\n_L[0](PY_TEST_EXCLUDES)\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("augassign_bound_mutator_store",
             '_BOX = []\n_L = []\n_L += [_BOX.append]\n_L[0](PY_TEST_EXCLUDES)\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("rebind_intermediate_alias_keeps_link",
             '_BOX = [None]\n_MID = _BOX\n_ALIAS = _MID\n_MID = []\n'
             '_BOX[0] = PY_TEST_EXCLUDES\n_ALIAS[0].append("tests/formal/**")\n'),
            ("rebind_intermediate_alias_keeps_bound_mutator",
             '_BOX = []\n_MID = _BOX\n_APP = _MID.append\n_MID = []\n'
             '_APP(PY_TEST_EXCLUDES)\n_BOX[0].append("tests/formal/**")\n'),
            ("append_bound_mutator_empty_tags",
             '_BOX = []\n_FNS = []\n_FNS.append(_BOX.append)\n'
             '_FNS[0](PY_TEST_EXCLUDES)\n_BOX[0].append("tests/formal/**")\n'),
            ("dict_get_receiver_append",
             '_BOX = []\n{"k": _BOX}.get("k").append(PY_TEST_EXCLUDES)\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("ifexp_receiver_append",
             '_BOX = []\n(_BOX if True else []).append(PY_TEST_EXCLUDES)\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("inline_list_bound_mutator_call",
             '_BOX = []\n[_BOX.append][0](PY_TEST_EXCLUDES)\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("unlinked_append_then_subscript",
             '_OUT = []\n_BOX = [None]\n_OUT.append(_BOX)\n'
             '_BOX[0] = PY_TEST_EXCLUDES\n_OUT[0][0].append("tests/formal/**")\n'),
            ("unlinked_setdefault_then_subscript",
             '_OUT = {}\n_BOX = [None]\n_OUT.setdefault("k", _BOX)\n'
             '_OUT["k"][0] = PY_TEST_EXCLUDES\n_BOX[0].append("tests/formal/**")\n'),
            ("self_ref_rebind_concat_keeps_nested_link",
             '_C = [None]\n_A = [_C]\n_A = _A + []\n'
             '_C[0] = PY_TEST_EXCLUDES\n_A[0][0].append("tests/formal/**")\n'),
            ("self_ref_rebind_slice_keeps_nested_link",
             '_C = [None]\n_A = [_C]\n_A = _A[:]\n'
             '_C[0] = PY_TEST_EXCLUDES\n_A[0][0].append("tests/formal/**")\n'),
            ("unpacked_subscript_non_literal_rhs_keeps_root_link",
             '_BOX = [None]\n_A = [_BOX, None]\n_PAIR = (1, 2)\n_A[1], _X = _PAIR\n'
             '_BOX[0] = PY_TEST_EXCLUDES\n_A[0][0].append("tests/formal/**")\n'),
            ("tuple_swap_preserves_taint_and_nested_link",
             '_C = [None]\n_A = [_C]\n_B = []\n_A, _B = _B, _A\n'
             '_C[0] = PY_TEST_EXCLUDES\n_B[0][0].append("tests/formal/**")\n'),
            ("tuple_overwrite_then_read_preserves_taint",
             '_X = PY_TEST_EXCLUDES\n_X, _Y = [], _X\n'
             '_Y.append("tests/formal/**")\n'),
            ("chained_unpacked_overwrite_then_read",
             '_X = PY_TEST_EXCLUDES\n_X, _Y = _Z = [], _X\n'
             '_Z[1].append("tests/formal/**")\n'),
        ))
        # Rebinding detaches prior captured bound mutators, while a live alias stays tracked.
        rebind_ok = (
            live + '\n_BOX = ["old"]\n_F = _BOX.append\n_BOX = ["new"]\n'
            '_F(PY_TEST_EXCLUDES)\n_BOX[0].append("fp_mut")\n'
        )
        self.assertEqual(bba.compare_build_bazel_anchors(live, rebind_ok), ())
        rebind_alias_bad = (
            live + '\n_BOX = ["old"]\n_ALIAS = _BOX\n_F = _BOX.append\n_BOX = ["new"]\n'
            '_F(PY_TEST_EXCLUDES)\n_ALIAS[0].append("real_mut")\n'
        )
        errs = bba.compare_build_bazel_anchors(live, rebind_alias_bad)
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" for e in errs), errs)

    def test_taint_graph_getattr_and_container_accessors(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        self._assert_mutated_suffixes(live, (
            ("getattr_in_comp",
             '[g(PY_TEST_EXCLUDES, "append")("tests/formal/**") for g in [getattr]]\n'),
            ("getattr_in_container_append",
             '_G = []\n_G.append(getattr)\n'
             '_ = _G[0](PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("getattr_in_augassign",
             '_G = []\n_G += [getattr]\n'
             '_ = _G[0](PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("getattr_mutator_alias_links_receiver_and_arg",
             '_BOX = []\n_ITEM = [None]\n_APP = getattr(_BOX, "append")\n_APP(_ITEM)\n'
             '_ITEM[0] = PY_TEST_EXCLUDES\n_BOX[0][0].append("tests/formal/**")\n'),
            ("getattr_mutator_direct_call_links_receiver_and_arg",
             '_BOX = []\n_ITEM = [None]\ngetattr(_BOX, "append")(_ITEM)\n'
             '_ITEM[0] = PY_TEST_EXCLUDES\n_BOX[0][0].append("tests/formal/**")\n'),
            ("getattr_non_const_mutator_name",
             '_BOX = []\n_ITEM = [None]\n_M = "append"\n_APP = getattr(_BOX, _M)\n'
             '_APP(_ITEM)\n_ITEM[0] = PY_TEST_EXCLUDES\n_BOX[0][0].append("tests/formal/**")\n'),
            ("getattr_concat_mutator_direct_call",
             '_BOX = []\n_ITEM = [None]\ngetattr(_BOX, "app" + "end")(_ITEM)\n'
             '_ITEM[0] = PY_TEST_EXCLUDES\n_BOX[0][0].append("tests/formal/**")\n'),
            ("getattr_dict_get_var_call",
             '_G = {"k": getattr}\n'
             '_G.get("k")(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("getattr_dict_get_inline_assign",
             '_G = {"k": getattr}.get("k")\n'
             '_G(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("getattr_list_copy_subscript_call",
             '_L = [getattr]\n'
             '_L.copy()[0](PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("getattr_list_pop_assign",
             '_G = [getattr].pop()\n'
             '_G(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("getattr_dict_get_delayed_box_link",
             '_BOX = []\n_ITEM = [None]\n_D = {"g": getattr}\n'
             '_D.get("g")(_BOX, "append")(_ITEM)\n'
             '_ITEM[0] = PY_TEST_EXCLUDES\n_BOX[0][0].append("tests/formal/**")\n'),
            ("getattr_starred_args_var_delayed_box_link",
             '_BOX = []\n_ITEM = [None]\n_ARGS = (_BOX, "append")\n'
             'getattr(*_ARGS)(_ITEM)\n'
             '_ITEM[0] = PY_TEST_EXCLUDES\n_BOX[0][0].append("tests/formal/**")\n'),
            ("getattr_starred_list_literal_bound_mutator",
             '_BOX = []\n_F = getattr(*[_BOX, "append"])\n'
             '_F(PY_TEST_EXCLUDES)\n_BOX[0].append("tests/formal/**")\n'),
            ("chained_getattr_dict_get_call",
             'getattr({"k": getattr}, "get")("k")'
             '(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("chained_getattr_dict_get_assigned",
             '_G = getattr({"k": getattr}, "get")("k")\n'
             '_G(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("chained_getattr_list_pop_call",
             'getattr([getattr], "pop")()(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("subscript_bound_get_call",
             '_D = {"g": getattr}\n'
             '[_D.get][0]("g")(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("ifexp_bound_get_call",
             '_G = ({"g": getattr}.get if True else {}.pop)("g")\n'
             '_G(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("named_dict_get_var_call_getattr",
             '_GET = {"g": getattr}.get\n'
             '_GET("g")(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("named_list_pop_var_call_getattr",
             '_POP = [getattr].pop\n'
             '_POP()(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("appended_box_pop_var_call_getattr",
             '_BOX = []\n_BOX.append(getattr)\n_POP = _BOX.pop\n'
             '_POP()(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("prebound_pop_delayed_append_getattr",
             '_BOX = []\n_POP = _BOX.pop\n_BOX.append(getattr)\n'
             '_POP()(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("dict_subscript_delayed_store_prebound_get_getattr",
             '_D = {}\n_GET = _D.get\n_D["g"] = getattr\n'
             '_GET("g")(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("dict_subscript_delayed_store_postbound_get_getattr",
             '_D = {}\n_D["g"] = getattr\n_GET = _D.get\n'
             '_GET("g")(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("dict_setdefault_delayed_store_getattr",
             '_D = {}\n_GET = _D.get\n_D.setdefault("g", getattr)\n'
             '_GET("g")(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("lambda_wrapped_getattr",
             '_F = lambda: getattr\n'
             '_F()(PY_TEST_EXCLUDES, "append")("tests/formal/**")\n'),
            ("bound_get_subscript_taint",
             '_D = {"k": [None]}\n_GET = _D.get\n_GET("k")[0] = PY_TEST_EXCLUDES\n'
             '_D["k"][0].append("tests/formal/**")\n'),
            ("getattr_get_subscript_taint",
             '_D = {"k": [None]}\ngetattr(_D, "get")("k")[0] = PY_TEST_EXCLUDES\n'
             '_D["k"][0].append("tests/formal/**")\n'),
            ("bound_get_augassign_taint",
             '_D = {"k": [[]]}\n_GET = _D.get\n_GET("k")[0] += [PY_TEST_EXCLUDES]\n'
             '_D["k"][0][0].append("tests/formal/**")\n'),
            ("bound_get_comp_target_taint",
             '_D = {"k": [None]}\n_GET = _D.get\n'
             '_ = [0 for _GET("k")[0] in [PY_TEST_EXCLUDES]]\n'
             '_D["k"][0].append("tests/formal/**")\n'),
            ("bound_get_fallback_arg_taint",
             '_D = {}\n_BOX = [None]\n_GET = _D.get\n'
             '_GET("k", _BOX)[0] = PY_TEST_EXCLUDES\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("getattr_get_fallback_arg_taint",
             '_BOX = [None]\ngetattr({}, "get")("k", _BOX)[0] = PY_TEST_EXCLUDES\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("bound_get_fallback_augassign_taint",
             '_D = {}\n_BOX = [[]]\n_GET = _D.get\n'
             '_GET("k", _BOX)[0] += [PY_TEST_EXCLUDES]\n'
             '_BOX[0][0].append("tests/formal/**")\n'),
            ("comp_wrapped_bound_get_taint",
             '_D = {"k": [None]}\n_GET = _D.get\n'
             '[x for x in [_GET("k")]][0][0] = PY_TEST_EXCLUDES\n'
             '_D["k"][0].append("tests/formal/**")\n'),
            ("comp_wrapped_getattr_get_taint",
             '_BOX = [None]\n_D = {"k": _BOX}\n'
             '[getattr(_D, "get")("k") for _ in [1]][0][0] = PY_TEST_EXCLUDES\n'
             '_BOX[0].append("tests/formal/**")\n'),
        ))

    def test_taint_graph_comprehension_scoping_and_fixpoints(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        self._assert_mutated_suffixes(live, (
            ("sibling_comp_same_var",
             '_ALIAS = PY_TEST_EXCLUDES\n'
             '_ = (_ALIAS.append("tests/formal/**"), [0 for _ALIAS in [1]])\n'),
            ("self_iter_comp_shadow",
             '_ALIAS = PY_TEST_EXCLUDES\n'
             '_ = [_ALIAS.append("tests/formal/**") for _ALIAS in [_ALIAS]]\n'),
            ("comp_bridged_non_comp_link",
             '_OUT = []\n_BOX = [None]\n_ = [_OUT.append(x) for x in [_BOX]]\n'
             '_BOX[0] = PY_TEST_EXCLUDES\n_OUT[0][0].append("tests/formal/**")\n'),
            ("sibling_comp_preserves_non_comp_link",
             '_OUT = []\n_BOX = [None]\n_ = (_OUT.append(_BOX), [0 for i in [1]])\n'
             '_BOX[0] = PY_TEST_EXCLUDES\n_OUT[0][0].append("tests/formal/**")\n'),
            ("sibling_comp_same_name_preserves_outer_link",
             '_OUT = []\n_BOX = [None]\n_ = (_OUT.append(_BOX), [0 for _BOX in [1]])\n'
             '_BOX[0] = PY_TEST_EXCLUDES\n_OUT[0][0].append("tests/formal/**")\n'),
            ("sibling_comp_same_name_preserves_outer_bound_mutator",
             '_BOX = []\n_FNS = []\n_ = (_FNS.append(_BOX.append), [0 for _BOX in [1]])\n'
             '_FNS[0](PY_TEST_EXCLUDES)\n_BOX[0].append("tests/formal/**")\n'),
            ("bare_comp_self_shadow_preserves_outer_link",
             '_BOX = [None]\n_OUT = []\n[_OUT.append(_BOX) for _BOX in [_BOX]]\n'
             '_BOX[0] = PY_TEST_EXCLUDES\n_OUT[0][0].append("tests/formal/**")\n'),
            ("bare_comp_self_shadow_preserves_outer_bound_mutator",
             '_BOX = []\n_FNS = []\n[_FNS.append(_BOX.append) for _BOX in [_BOX]]\n'
             '_FNS[0](PY_TEST_EXCLUDES)\n_BOX[0].append("tests/formal/**")\n'),
            ("same_named_comp_target_preserves_preexisting_alias_link",
             '_BOX = []\n_A = _BOX\n_ITEM = [None]\n_ = [_A.append(_ITEM) for _A in [_A]]\n'
             '_ITEM[0] = PY_TEST_EXCLUDES\n_BOX[0][0].append("tests/formal/**")\n'),
            ("comp_later_gen_rebind_does_not_hide_earlier_if_mut",
             '[0 for x in [PY_TEST_EXCLUDES] if x.append("tests/formal/**") for x in [1]]\n'),
            ("comp_later_gen_iter_uses_earlier_loop_var",
             '[0 for a in [PY_TEST_EXCLUDES] for a in [a.append("tests/formal/**")]]\n'),
            ("comp_if_multi_step_reverse_order_fixpoint",
             '[0 for b in [[]] for f in [[]] '
             'if (f.append(b.append), f[0](PY_TEST_EXCLUDES), '
             'b[0].append("tests/formal/**"))]\n'),
            ("comp_bound_mutator_on_loop_var",
             '_BOX = []\n_FNS = [x.append for x in [_BOX]]\n'
             '_FNS[0](PY_TEST_EXCLUDES)\n_BOX[0].append("tests/formal/**")\n'),
            ("comp_getattr_mutator_on_loop_var",
             '_BOX = []\n_ITEM = [None]\n_FNS = [getattr(x, "append") for x in [_BOX]]\n'
             '_FNS[0](_ITEM)\n_ITEM[0] = PY_TEST_EXCLUDES\n'
             '_BOX[0][0].append("tests/formal/**")\n'),
            ("comp_getattr_loop_var_func",
             '_BOX = []\n_FNS = [g(_BOX, "append") for g in [getattr]]\n'
             '_FNS[0](PY_TEST_EXCLUDES)\n_BOX[0].append("tests/formal/**")\n'),
            ("comp_subscript_target_guarded_direct",
             '[0 for PY_TEST_EXCLUDES[0] in ["tests/formal/**"]]\n'),
            ("comp_subscript_target_taint_propagation",
             '_BOX = [None]\n_ = [0 for _BOX[0] in [PY_TEST_EXCLUDES]]\n'
             '_BOX[0].append("tests/formal/**")\n'),
            ("simultaneous_assign_comp_bound_mutator_uses_alias_map",
             '_BOX = []\n_X = _BOX\n_X, _FNS = [], [_X.append for _ in [1]]\n'
             '_FNS[0](PY_TEST_EXCLUDES)\n_BOX[0].append("tests/formal/**")\n'),
            ("comp_cross_iteration_parts_to_if_taint",
             '[f(PY_TEST_EXCLUDES) for x in [[]] for f in [x.append] '
             'for y in [1, 2] if (not x) or x[0].append("tests/formal/**")]\n'),
            ("comp_cross_iteration_later_if_to_earlier_if_taint",
             '[0 for x in [[]] for f in [x.append] for y in [1, 2] '
             'if (not x) or x[0].append("tests/formal/**") if f(PY_TEST_EXCLUDES) or True]\n'),
            ("nested_comp_inside_if_not_overwritten",
             '[0 for _ in [1] if [x.append("tests/formal/**") for x in [PY_TEST_EXCLUDES]]]\n'),
            ("nested_comp_inside_secondary_iter_not_overwritten",
             '[0 for _ in [1] for _ in '
             '[x.append("tests/formal/**") for x in [PY_TEST_EXCLUDES]]]\n'),
            ("comp_if_links_bound_receiver_to_outer_box",
             '_BOX = []\n_FNS = [x.append for x in [[]] if (_BOX.append(x), True)]\n'
             '_FNS[0](PY_TEST_EXCLUDES)\n_BOX[0].append("tests/formal/**")\n'),
        ))

    def test_taint_scope_isolation_and_duplicate_line_anchoring(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        # Comprehension loop vars and `getattr` do not leak or bridge unrelated locals.
        getattr_no_bridge_sub = (
            live + '\n_BOX = [None]\n_APP = getattr(_BOX, "append")\n'
            '_OTHER = getattr([], "index")\n_BOX[0] = PY_TEST_EXCLUDES\n'
            '_OTHER.append("safe")\n'
        )
        self.assertEqual(bba.compare_build_bazel_anchors(live, getattr_no_bridge_sub), ())
        getattr_no_bridge_app = (
            live + '\n_BOX = []\n_APP = getattr(_BOX, "append")\n'
            '_OTHER = getattr([], "index")\n_BOX.append(PY_TEST_EXCLUDES)\n'
            '_OTHER.append("safe")\n'
        )
        other_ln = len(getattr_no_bridge_app.splitlines())
        app_errs = bba.compare_build_bazel_anchors(live, getattr_no_bridge_app)
        self.assertNotIn(other_ln, {e.line for e in app_errs}, app_errs)
        # Duplicate rules/suites/comps anchor on the added duplicate line.
        base_lines = len(live.splitlines())
        for label, dup_stmt in (
            ("dup_all_tests", 'test_suite(name = "all_tests", tests = [])\n'),
            ("dup_py_test",
             'py_test(name = "core_emu_core_import_test", srcs = ["other.py"])\n'),
            ("dup_js_test",
             'js_test(name = "gerrit_ui_react_test", entry_point = "other.js")\n'),
            ("dup_py_comp", '[py_test(name = f, srcs = [f]) for f in _ALL_PY_TEST_SRCS]\n'),
        ):
            with self.subTest(dup_anchor=label):
                d_errs = bba.compare_build_bazel_anchors(live, live + "\n" + dup_stmt)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" and e.line > base_lines
                        for e in d_errs),
                    d_errs,
                )
        # CORE_ONLY_ROOT_TEST_FILES and STANDALONE_TEST_EXCLUDES anchor on the edited symbol.
        core_glob = (
            'CORE_ONLY_TEST_FILES = glob(["tests/core/**/*_test.py"], '
            'exclude = CORE_ONLY_EXCLUDED_TESTS)'
        )
        root_pre = live.replace(
            core_glob,
            'CORE_ONLY_ROOT_TEST_FILES = ["tests/root_a_test.py"]\n'
            f'{core_glob} + CORE_ONLY_ROOT_TEST_FILES',
        )
        root_post = root_pre.replace('["tests/root_a_test.py"]', '[]')
        r_errs = bba.compare_build_bazel_anchors(root_pre, root_post)
        root_ln = bba.extract_build_bazel_anchors(root_post).lines["CORE_ONLY_ROOT_TEST_FILES"]
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_GLOB_SHRUNK" and e.line == root_ln for e in r_errs),
            r_errs,
        )
        excl_post = live.replace(
            '"tests/core/emu_core_import_test.py",',
            '"tests/core/emu_core_import_test.py", "tests/extra_standalone_test.py",',
        )
        ex_errs = bba.compare_build_bazel_anchors(live, excl_post)
        excl_ln = bba.extract_build_bazel_anchors(excl_post).lines["STANDALONE_TEST_EXCLUDES"]
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_STANDALONE_UNMAPPED" and e.line == excl_ln
                for e in ex_errs),
            ex_errs,
        )
        paths_pre = 'paths = ["a"]\n' + live
        paths_post = 'paths = ["a"]\n' + live + '\npaths.append("b")\n'
        self.assertEqual(bba.compare_build_bazel_anchors(paths_pre, paths_post), ())
        f_pre = 'f = ["a"]\n' + live
        f_post = 'f = ["a", "b"]\n' + live
        self.assertEqual(bba.compare_build_bazel_anchors(f_pre, f_post), ())
        comp_outer_no_leak = (
            live + '\nf = ["safe"]\n_Y = [f for f in CORE_ONLY_TEST_FILES]\nf.append("x")\n'
        )
        self.assertEqual(bba.compare_build_bazel_anchors(live, comp_outer_no_leak), ())

    def test_transitive_core_only_helpers_expand_and_guard_mutations(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        core_glob = (
            'CORE_ONLY_TEST_FILES = glob(["tests/core/**/*_test.py"], '
            'exclude = CORE_ONLY_EXCLUDED_TESTS)'
        )
        trans_pre = live.replace(
            core_glob,
            '_EXTRA = ["tests/extra_test.py"]\n'
            'CORE_ONLY_ROOT_TEST_FILES = ["tests/root_a_test.py"] + _EXTRA\n'
            f'{core_glob} + CORE_ONLY_ROOT_TEST_FILES',
        )
        self.assertEqual(bba.compare_build_bazel_anchors(trans_pre, trans_pre), ())
        trans_shrunk = trans_pre.replace('["tests/extra_test.py"]', '[]')
        shrunk_errs = bba.compare_build_bazel_anchors(trans_pre, trans_shrunk)
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_GLOB_SHRUNK" for e in shrunk_errs), shrunk_errs)
        trans_inlined = live.replace(
            core_glob,
            'CORE_ONLY_ROOT_TEST_FILES = ["tests/root_a_test.py", "tests/extra_test.py"]\n'
            f'{core_glob} + CORE_ONLY_ROOT_TEST_FILES',
        )
        self.assertEqual(bba.compare_build_bazel_anchors(trans_pre, trans_inlined), ())
        non_lit_post = trans_pre.replace('["tests/extra_test.py"]', 'some_call()')
        non_lit_errs = bba.compare_build_bazel_anchors(trans_pre, non_lit_post)
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_ANCHOR_DROPPED" for e in non_lit_errs), non_lit_errs)
        for label, bad_src in (
            ("core_helper_mutated", trans_pre + '\n_EXTRA.clear()\n'),
            ("core_helper_rebound_after_use",
             trans_pre.replace('_EXTRA = ["tests/extra_test.py"]', '_EXTRA = []')
             + '\n_EXTRA = ["tests/extra_test.py"]\n'),
        ):
            with self.subTest(core_helper=label):
                errs = bba.compare_build_bazel_anchors(trans_pre, bad_src)
                self.assertTrue(
                    any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" for e in errs), errs)

    def test_nested_mutator_comprehension_stays_fast_and_bounded(self) -> None:
        live = _SAMPLE_BUILD_BAZEL
        # 14-level nested mutator calls wrapping comprehensions must finish quickly
        # via memoization rather than scaling exponentially.
        expr = "1"
        for _ in range(14):
            expr = f"[x.append({expr}) for _ in [1]]"
        benign = live + f"\nx = []\n_A = x.append({expr})\n"
        t0 = time.monotonic()
        self.assertEqual(bba.compare_build_bazel_anchors(live, benign), ())
        self.assertLess(time.monotonic() - t0, 0.5)

        mut_expr = 'PY_TEST_EXCLUDES.append("tests/formal/**")'
        for _ in range(12):
            mut_expr = f"[x.append({mut_expr}) for _ in [1]]"
        mutated = live + f"\nx = []\n_A = x.append({mut_expr})\n"
        t1 = time.monotonic()
        errs = bba.compare_build_bazel_anchors(live, mutated)
        self.assertLess(time.monotonic() - t1, 0.5)
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_ANCHOR_MUTATED" for e in errs), errs)

        # Exhausting the taint step budget fails closed as a parse/depth error.
        orig_steps = bba_taint._MAX_TAINT_STEPS
        try:
            bba_taint._MAX_TAINT_STEPS = 5
            budget_errs = bba.compare_build_bazel_anchors(live, mutated)
        finally:
            bba_taint._MAX_TAINT_STEPS = orig_steps
        self.assertTrue(
            any(e.code == "RATCHET_BUILD_PARSE_ERROR" for e in budget_errs), budget_errs)


if __name__ == "__main__":
    unittest.main()
