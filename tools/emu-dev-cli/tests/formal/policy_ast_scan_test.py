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
"""Unit tests for `policy_ast_scan*`, `policy_ast_immutability`, and `policy_ast_eval`."""

from __future__ import annotations

import ast
from pathlib import Path
import sys
import unittest

from core.architecture_validators import validate_pure_zero_io_module
from lib.formal import (
    policy_ast_eval as pae,
    policy_ast_immutability as immutability,
    policy_ast_record_check as record_check,
    policy_ast_scan_state as scan_state,
    policy_ast_types as pat,
)

REPO_ROOT: Path = Path(__file__).absolute().parents[2]

_POLICY_AST_MODULES: tuple[str, ...] = (
    "src/lib/formal/policy_ast_scan_state.py",
    "src/lib/formal/policy_ast_immutability.py",
    "src/lib/formal/policy_ast_record_check.py",
    "src/lib/formal/policy_ast_scan.py",
    "src/lib/formal/policy_ast_eval.py",
)


def _error_text(errors: tuple[pat.PolicyEvalError, ...]) -> str:
    return " | ".join(e.message for e in errors)


class PolicyAstScanStateTest(unittest.TestCase):
    """Covers pure state, target root helpers, immutability, and readability checks."""

    def test_pure_zero_io_and_readability_invariants(self) -> None:
        for rel in _POLICY_AST_MODULES:
            with self.subTest(rel=rel):
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertEqual(validate_pure_zero_io_module(src, rel), [])
                markers = pae.extract_module_ratchet_markers(src, filename=rel)
                self.assertTrue(markers.ok, markers.errors)
                self.assertTrue(markers.markers.pure_zero_io)
                lines = src.splitlines()
                self.assertLessEqual(len(lines), 480)
                max_len = max((len(line) for line in lines), default=0)
                self.assertLessEqual(max_len, 100)

    def test_container_root_name_and_written_names(self) -> None:
        self.assertEqual(
            scan_state.container_root_name(ast.parse("a['b'][0]", mode="eval").body),
            "a",
        )
        self.assertIsNone(
            scan_state.container_root_name(ast.parse("f()['x']", mode="eval").body)
        )
        tgt = ast.parse("(a, [b['k'], *c.d]) = x").body[0].targets[0]
        self.assertEqual(scan_state.written_names(tgt), ("a", "b", "c"))
        self.assertEqual(
            scan_state.bind_target_names(ast.parse("(a, [*b, c]) = x").body[0].targets[0]),
            ("a", "b", "c"),
        )
        self.assertEqual(scan_state.written_names(ast.parse("1", mode="eval").body), ())

    def test_is_runtime_immutable_expr_classification(self) -> None:
        records = frozenset({"ProtectedPackageBoundary"})
        mut = frozenset({"MUT_DICT", "MUT_LIST"})
        immutable_exprs = (
            "True",
            "42",
            "-3.5",
            "'hello'",
            "('a', 'b')",
            "tuple([1, 2])",
            "frozenset({'a', 'b'})",
            "MappingProxyType({'k': 1})",
            "types.MappingProxyType({'k': ('v',)})",
            "LayerImportPolicy(policy_id='p', path_prefixes=('a/',))",
            "ProtectedPackageBoundary(included_subtree_globs=('src/**',))",
        )
        for expr in immutable_exprs:
            with self.subTest(immutable=expr):
                node = ast.parse(expr, mode="eval").body
                self.assertTrue(immutability.is_runtime_immutable_expr(node, mut, records))
        mutable_exprs = (
            "{'a': 1}",
            "[1, 2]",
            "{1, 2}",
            "dict(a=1)",
            "list((1, 2))",
            "set(['a'])",
            "([1],)",
            "MappingProxyType(MUT_DICT)",
            "MappingProxyType({**{'a': 1}})",
            "LayerImportPolicy(policy_id='p', path_prefixes=MUT_LIST)",
            "ProtectedPackageBoundary(included_subtree_globs=['src/**'])",
        )
        for expr in mutable_exprs:
            with self.subTest(mutable=expr):
                node = ast.parse(expr, mode="eval").body
                self.assertFalse(immutability.is_runtime_immutable_expr(node, mut, records))

    def test_invalidate_mutated_root_evicts_target_and_deps(self) -> None:
        st = scan_state.PolicyEvalState(
            filename="m.py",
            targets=frozenset({"X"}),
            allowed_records=frozenset(),
            strict_statements=False,
        )
        st.env["BASE"] = {"a": 1}
        st.env["X"] = {"a": 1}
        st.env_deps["X"] = {"BASE"}
        st.invalidate_mutated_root("BASE", 10, "BASE.clear()")
        self.assertEqual(len(st.errors), 1)
        self.assertEqual(st.errors[0].binding, "X")
        self.assertNotIn("BASE", st.env)
        self.assertNotIn("X", st.env)


class PolicyAstRecordCheckTest(unittest.TestCase):
    """Covers declarative frozen record class and strict module validation."""

    def test_declarative_record_class_accepts_pure_frozen_boundary(self) -> None:
        src = (
            "from dataclasses import dataclass\n"
            "from typing import Literal\n"
            "@dataclass(frozen=True)\n"
            "class ProtectedPackageBoundary:\n"
            "    included_subtree_globs: tuple[str, ...]\n"
            "    note: Literal['safe note!'] = 'safe note!'\n"
            "    def __post_init__(self) -> None:\n"
            "        object.__setattr__(\n"
            "            self,\n"
            "            'included_subtree_globs',\n"
            "            tuple(g for g in self.included_subtree_globs),\n"
            "        )\n"
            "    def summary(self) -> str:\n"
            "        return self.note\n"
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

    def test_declarative_record_class_rejects_bad_fields(self) -> None:
        bad_cases = (
            (
                "wrong_first_field",
                "@dataclass(frozen=True)\nclass ProtectedPackageBoundary:\n"
                "    label: str\n    included_subtree_globs: tuple[str, ...]\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',), ('b',))\n",
            ),
            (
                "duplicate_field",
                "from dataclasses import dataclass\n@dataclass(frozen=True)\n"
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "    included_subtree_globs: tuple[str, ...] = ()\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',), ())\n",
            ),
            (
                "classvar_field",
                "from typing import ClassVar\n@dataclass(frozen=True)\n"
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: ClassVar[tuple[str, ...]] = ('a',)\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary()\n",
            ),
            (
                "string_classvar_field",
                "@dataclass(frozen=True)\nclass ProtectedPackageBoundary:\n"
                "    included_subtree_globs: 'ClassVar[tuple[str, ...]]' = ('a',)\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary()\n",
            ),
            (
                "unparseable_string_classvar_token",
                "@dataclass(frozen=True)\nclass ProtectedPackageBoundary:\n"
                "    included_subtree_globs: 'ClassVar !!' = ('a',)\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary()\n",
            ),
            (
                "deep_nested_string_ann",
                "class ProtectedPackageBoundary:\n"
                f"    included_subtree_globs: {repr(repr(repr(repr(repr('int')))))}\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
        )
        expected = "non-declarative top-level ClassDef forbidden"
        for label, src in bad_cases:
            with self.subTest(label=label):
                res = pae.extract_manifest_globs(src)
                self.assertFalse(res.ok)
                self.assertIn(expected, _error_text(res.errors))

    def test_declarative_record_class_rejects_bad_decorators_and_order(self) -> None:
        bad_cases = (
            (
                "non_frozen_dataclass",
                "@dataclass(frozen=False)\nclass ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
            (
                "shadowed_dataclass_decorator",
                "from evil import dataclass\n@dataclass(frozen=True)\n"
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
            (
                "default_before_non_default",
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...] = ('a',)\n    extra: str\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',), 'x')\n",
            ),
        )
        expected = "non-declarative top-level ClassDef forbidden"
        for label, src in bad_cases:
            with self.subTest(label=label):
                res = pae.extract_manifest_globs(src)
                self.assertFalse(res.ok)
                self.assertIn(expected, _error_text(res.errors))

        aliased_cases = (
            (
                "aliased_classvar_import",
                "import of 'ClassVar' is forbidden",
                "from typing import ClassVar as CV\n@dataclass(frozen=True)\n"
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: CV[tuple[str, ...]] = ('a',)\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary()\n",
            ),
            (
                "aliased_initvar_import",
                "import of 'InitVar' is forbidden",
                "from dataclasses import InitVar as IV\n"
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: IV[tuple[str, ...]] = ('a',)\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary()\n",
            ),
        )
        for label, exp_msg, src in aliased_cases:
            with self.subTest(label=label):
                res = pae.extract_manifest_globs(src)
                self.assertFalse(res.ok)
                self.assertIn(exp_msg, _error_text(res.errors))

    def test_declarative_record_class_rejects_unsafe_methods_and_redefs(self) -> None:
        bad_cases = (
            (
                "impure_post_init",
                "non-declarative top-level ClassDef forbidden",
                "@dataclass(frozen=True)\nclass ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "    def __post_init__(self) -> None:\n        print('side effect')\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
            (
                "mutable_list_coercion_post_init",
                "non-declarative top-level ClassDef forbidden",
                "from dataclasses import dataclass\n@dataclass(frozen=True)\n"
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "    def __post_init__(self) -> None:\n"
                "        object.__setattr__(self, 'included_subtree_globs', "
                "list(self.included_subtree_globs))\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
            (
                "filtered_genexp_post_init",
                "non-declarative top-level ClassDef forbidden",
                "from dataclasses import dataclass\n@dataclass(frozen=True)\n"
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "    def __post_init__(self) -> None:\n"
                "        object.__setattr__(self, 'included_subtree_globs', "
                "tuple(g for g in self.included_subtree_globs if g))\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
            (
                "non_plain_post_init_sig",
                "non-declarative top-level ClassDef forbidden",
                "from dataclasses import dataclass\n@dataclass(frozen=True)\n"
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "    def __post_init__(self, extra: int = 1) -> None:\n        pass\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
            (
                "dunder_method_forbidden",
                "non-declarative top-level ClassDef forbidden",
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "    def __repr__(self) -> str:\n        return ''\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
            (
                "post_class_shadowed_coercion_post_init",
                "shadowing `object` or coercion builtin with `__post_init__` is forbidden",
                "from dataclasses import dataclass\n@dataclass(frozen=True)\n"
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "    def __post_init__(self) -> None:\n"
                "        object.__setattr__(self, 'included_subtree_globs', "
                "tuple(self.included_subtree_globs))\n"
                "tuple = 1\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
        )
        for label, expected, src in bad_cases:
            with self.subTest(label=label):
                res = pae.extract_manifest_globs(src)
                self.assertFalse(res.ok)
                self.assertIn(expected, _error_text(res.errors))

    def test_declarative_record_class_rejects_redefinitions(self) -> None:
        bad_cases = (
            (
                "duplicate_record_def",
                "redefinition of record class 'ProtectedPackageBoundary' is forbidden",
                "class ProtectedPackageBoundary:\n    included_subtree_globs: tuple[str, ...]\n"
                "class ProtectedPackageBoundary:\n    included_subtree_globs: tuple[str, ...]\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
            (
                "import_redefines_record",
                "redefinition of record class via import is forbidden",
                "class ProtectedPackageBoundary:\n    included_subtree_globs: tuple[str, ...]\n"
                "from evil import ProtectedPackageBoundary\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n",
            ),
        )
        for label, expected, src in bad_cases:
            with self.subTest(label=label):
                res = pae.extract_manifest_globs(src)
                self.assertFalse(res.ok)
                self.assertIn(expected, _error_text(res.errors))

    def test_declarative_record_class_rejects_redefinition_after_nested_use(self) -> None:
        record_def = "class Inner:\n    value: str\n"
        allowed = frozenset({"Inner", "Outer"})
        nested_uses = (
            ("positional_arg", "X = Outer(Inner('a'))\n"),
            ("keyword_arg", "X = Outer(item=Inner('a'))\n"),
            ("tuple_inside_record", "X = Outer((Outer(item=(Inner('a'),)),))\n"),
            ("helper_binding", "_helper = Outer(Inner('a'))\n"),
        )
        for label, use_src in nested_uses:
            with self.subTest(label=label):
                res = pae.extract_policy_bindings(
                    use_src + record_def,
                    target_names={"X"},
                    allowed_records=allowed,
                    strict_statements=True,
                )
                self.assertFalse(res.ok)
                self.assertIn(
                    "redefinition of record class 'Inner' is forbidden",
                    _error_text(res.errors),
                )

        unrelated = pae.extract_policy_bindings(
            "X = Outer('a')\n" + record_def,
            target_names={"X"},
            allowed_records=allowed,
            strict_statements=True,
        )
        self.assertTrue(unrelated.ok, unrelated.errors)

    def test_has_pure_func_header_and_record_defaults(self) -> None:
        ok_src = "def f(x: int = 1, *args: str, **kw: bool) -> str:\n    return ''\n"
        ok_fn = ast.parse(ok_src).body[0]
        assert isinstance(ok_fn, ast.FunctionDef)
        self.assertTrue(record_check.has_pure_func_header(ok_fn))

        bad_fn = ast.parse("def f(x: int = helper()) -> str:\n    return ''\n").body[0]
        assert isinstance(bad_fn, ast.FunctionDef)
        self.assertFalse(record_check.has_pure_func_header(bad_fn))

        dec_fn = ast.parse("@dec\ndef f() -> None:\n    pass\n").body[0]
        assert isinstance(dec_fn, ast.FunctionDef)
        self.assertFalse(record_check.has_pure_func_header(dec_fn))

        default_ok = (
            "DEFAULT_GLOBS = ('src/core/**',)\n"
            "class ProtectedPackageBoundary:\n"
            "    included_subtree_globs: tuple[str, ...] = DEFAULT_GLOBS\n"
            "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary()\n"
        )
        res_ok = pae.extract_manifest_globs(default_ok)
        self.assertTrue(res_ok.ok, res_ok.errors)
        self.assertEqual(
            res_ok.globs["VERIFIER_SELF_MODIFICATION_GLOBS"], frozenset({"src/core/**"})
        )

        for label, default_expr in (("mutable_list", "[]"), ("call_factory", "field()")):
            with self.subTest(label=label):
                bad_def = (
                    "class ProtectedPackageBoundary:\n"
                    f"    included_subtree_globs: tuple[str, ...] = {default_expr}\n"
                    "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary()\n"
                )
                res_bad = pae.extract_manifest_globs(bad_def)
                self.assertFalse(res_bad.ok)
                self.assertIn("non-declarative top-level ClassDef", _error_text(res_bad.errors))


class PolicyAstScanAndEvalTest(unittest.TestCase):
    """Covers direct top-level mutation/global checks and live policy extraction."""

    def test_rejects_global_import_and_direct_namespace_checks(self) -> None:
        bad_cases = (
            ("global_target", "global declaration of 'X'", "X = 1\ndef f():\n    global X\n"),
            (
                "global_dep",
                "global declaration of 'BASE'",
                "BASE = ('a',)\nX = BASE\ndef f():\n    global BASE\n",
            ),
            (
                "global_reserved",
                "global declaration of 'frozenset'",
                "X = ('a',)\ndef f():\n    global frozenset\n",
            ),
            (
                "import_builtins",
                "import of 'builtins' is forbidden",
                "import builtins as bi\nX = 1\n",
            ),
            (
                "from_builtins_import",
                "import from 'builtins' is forbidden",
                "from builtins import eval as e\nX = 1\n",
            ),
            (
                "from_sys_modules",
                "import of 'modules' is forbidden",
                "from sys import modules\nX = 1\n",
            ),
            (
                "direct_sys_modules",
                "access to sys.modules is forbidden",
                "import sys\n_ = sys.modules\nX = 1\n",
            ),
            (
                "direct_sys_getframe",
                "access to sys._getframe is forbidden",
                "import sys\n_ = sys._getframe()\nX = 1\n",
            ),
            (
                "dangerous_write_dunder_class",
                "attribute assignment on '__class__' is forbidden",
                "X = 1\nobj.__class__ = dict\n",
            ),
            (
                "dunder_call_setattr",
                "dynamic call setattr() is forbidden",
                "setattr.__call__(m, 'X', 2)\nX = 1\n",
            ),
            (
                "match_star_target_bind",
                "match pattern binds 'X'",
                "match (1, 2):\n    case [*X]:\n        pass\n",
            ),
            (
                "match_mapping_rest_bind",
                "match pattern binds 'X'",
                "match {'a': 1}:\n    case {**X}:\n        pass\n",
            ),
        )
        for label, expected, code in bad_cases:
            with self.subTest(label=label):
                res = pae.extract_policy_bindings(code, target_names={"X"})
                self.assertFalse(res.ok, f"Expected failure for {label}")
                self.assertIn(expected, _error_text(res.errors))

    def test_rejects_forbidden_references_in_match_patterns(self) -> None:
        bad_patterns = (
            ("value_pattern", "access to sys.modules is forbidden", "sys.modules.x"),
            (
                "class_pattern_name",
                "dynamic namespace reference 'globals' is forbidden",
                "globals()",
            ),
            ("class_pattern_attr", "access to '__globals__' is forbidden", "fn.__globals__.K()"),
            ("mapping_key", "access to '__dict__' is forbidden", "{obj.__dict__: 1}"),
            ("nested_sub_pattern", "access to '__dict__' is forbidden", "[K(a=obj.__dict__) | 2]"),
        )
        for label, expected, pattern in bad_patterns:
            module_src = f"match subject:\n    case {pattern}:\n        pass\n"
            class_src = (
                "class Holder:\n"
                "    match subject:\n"
                f"        case {pattern}:\n"
                "            pass\n"
            )
            for scope, code in (("module", module_src), ("class_body", class_src)):
                with self.subTest(label=label, scope=scope):
                    res = pae.extract_policy_bindings(code, target_names={"X"})
                    self.assertFalse(res.ok, f"Expected failure for {label}")
                    self.assertIn(expected, _error_text(res.errors))

        strict_helper = (
            "RETIRED_PATHS = frozenset({'src/old.py'})\n"
            "def helper(subject: object) -> bool:\n"
            "    match subject:\n"
            "        case sys.modules.x:\n"
            "            return True\n"
            "    return False\n"
        )
        strict_res = pae.extract_manifest_globs(strict_helper)
        self.assertFalse(strict_res.ok)
        self.assertIn("access to sys.modules is forbidden", _error_text(strict_res.errors))

        benign = (
            "X = 1\n"
            "match subject:\n"
            "    case Color.RED | {'k': 1} | [1, 2] | Point(x=0):\n"
            "        pass\n"
        )
        benign_res = pae.extract_policy_bindings(benign, target_names={"X"})
        self.assertTrue(benign_res.ok, benign_res.errors)

    def test_rejects_mutable_target_and_direct_container_mutations(self) -> None:
        bad_cases = (
            (
                "mutable_target_with_def",
                "top-level FunctionDef forbidden alongside mutable target",
                "X = {'a': 1}\ndef helper():\n    pass\n",
                False,
            ),
            (
                "mutable_target_with_imported_call",
                "non-literal assignment to 'y' forbidden alongside mutable target",
                "from evil import trigger\nX = {'a': 1}\ny = trigger()\n",
                False,
            ),
            (
                "mutable_target_with_unsafe_builtin",
                "non-literal assignment to 'y' forbidden alongside mutable target",
                "X = {'a': 1}\ny = input()\n",
                False,
            ),
            (
                "mutable_target_with_ann_call",
                "call or walrus in annotation forbidden with mutable target",
                "X = {'a': 1}\ny: make_type() = 1\n",
                False,
            ),
            (
                "class_augassign",
                "mutation of 'X' via class augassign 'BASE' is forbidden",
                "BASE = [1]\nX = BASE\nclass C:\n    BASE += [2]\n",
                False,
            ),
            (
                "strict_annotation_call",
                "call or walrus forbidden in strict annotation",
                "X: make_type() = 1\n",
                True,
            ),
        )
        for label, expected, code, strict in bad_cases:
            with self.subTest(label=label):
                res = pae.extract_policy_bindings(
                    code, target_names={"X"}, strict_statements=strict
                )
                self.assertFalse(res.ok, f"Expected failure for {label}")
                self.assertIn(expected, _error_text(res.errors))

    def test_mutable_target_allows_pure_literals_and_safe_zero_arg_calls(self) -> None:
        src = "X = ['a']\ny = 1\nz = object()\n"
        res = pae.extract_policy_bindings(src, target_names={"X"})
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.values["X"], ("a",))

        marker_src = "__FORBIDDEN_DOTTED_IMPORTS__ = ['lib.b', 'lib.a']\ny = 1\n"
        m_res = pae.extract_module_ratchet_markers(marker_src, filename="m.py")
        self.assertTrue(m_res.ok, m_res.errors)
        self.assertEqual(m_res.markers.forbidden_dotted_imports, ("lib.a", "lib.b"))

    def test_rejects_end_to_end_ast_scan_mutations_and_rebindings(self) -> None:
        bad_cases = (
            (
                "bound_mutator_append",
                "mutation of 'X' via X.append()",
                "X = [1]\nX.append(2)\n",
                False,
            ),
            (
                "unbound_mutator_append",
                "mutation of 'X' via append(X, ...)",
                "X = [1]\nlist.append(X, 2)\n",
                False,
            ),
            (
                "subscript_write",
                "mutation of 'X' via assignment on X[...]",
                "X = {'a': 1}\nX['a'] = 2\n",
                False,
            ),
            ("delete_target", "delete of 'X' is forbidden", "X = 1\ndel X\n", False),
            (
                "delete_subscript",
                "mutation of 'X' via delete on X[...]",
                "X = {'a': 1}\ndel X['a']\n",
                False,
            ),
            (
                "walrus_rebind",
                "walrus assignment to 'X' is forbidden",
                "X = 1\n_ = (X := 2)\n",
                False,
            ),
            (
                "dunder_dict_read",
                "access to '__dict__' is forbidden",
                "X = 1\n_ = obj.__dict__\n",
                False,
            ),
            (
                "wildcard_import",
                "wildcard import is forbidden",
                "from evil import *\nX = 1\n",
                False,
            ),
            ("duplicate_target", "duplicate assignment for 'X'", "X = 1\nX = 2\n", False),
            (
                "rebind_target_dep_literal",
                "rebinding of target dependency 'BASE' is forbidden",
                "BASE = ('a',)\nX = BASE\nBASE = ('b',)\n",
                False,
            ),
            (
                "rebind_target_dep_dynamic",
                "rebinding of target dependency 'BASE' is forbidden",
                "BASE = ('a',)\nX = BASE\nBASE = helper()\n",
                False,
            ),
            (
                "strict_duplicate_helper",
                "duplicate assignment for 'A'",
                "A = ('a',)\nA = ('b',)\nX = 1\n",
                True,
            ),
        )
        for label, expected, code, strict in bad_cases:
            with self.subTest(label=label):
                res = pae.extract_policy_bindings(
                    code, target_names={"X"}, strict_statements=strict
                )
                self.assertFalse(res.ok, f"Expected failure for {label}")
                self.assertIn(expected, _error_text(res.errors))

    def test_extract_module_ratchet_markers_validation_paths(self) -> None:
        valid = (
            "__PURE_ZERO_IO__: bool = True\n"
            "__GATE_CLOSURE_ENTRYPOINT__ = True\n"
            "__FORBIDDEN_DOTTED_IMPORTS__ = ('lib.b', 'lib.a', 'lib.a')\n"
        )
        ok = pae.extract_module_ratchet_markers(valid, filename="ok.py")
        self.assertTrue(ok.ok, ok.errors)
        self.assertTrue(ok.markers.pure_zero_io)
        self.assertTrue(ok.markers.gate_closure_entrypoint)
        self.assertEqual(ok.markers.forbidden_dotted_imports, ("lib.a", "lib.b"))

        bad_cases = (
            ("non_bool_pure", "must be bool literal", "__PURE_ZERO_IO__ = 'yes'\n"),
            ("non_bool_gate", "must be bool literal", "__GATE_CLOSURE_ENTRYPOINT__ = 1\n"),
            (
                "non_seq_forbidden",
                "must be sequence/set of str",
                "__FORBIDDEN_DOTTED_IMPORTS__ = 'a'\n",
            ),
            (
                "non_str_item",
                "every entry must be a str literal",
                "__FORBIDDEN_DOTTED_IMPORTS__ = (1, 'a')\n",
            ),
        )
        for label, expected, code in bad_cases:
            with self.subTest(label=label):
                res = pae.extract_module_ratchet_markers(code, filename="bad.py")
                self.assertFalse(res.ok)
                self.assertIn(expected, _error_text(res.errors))

    def test_benign_scoping_and_sys_platform_patterns_pass(self) -> None:
        scoped_src = (
            "import re\n"
            "import sys\n"
            "from types import SimpleNamespace\n"
            "BASE = ('a',)\n"
            "X = BASE\n"
            "class Outer:\n"
            "    import os as BASE\n"
            "    class BASE:\n"
            "        pass\n"
            "    plat = sys.platform\n"
            "_ = Outer.modules\n"
            "ns = SimpleNamespace(plat=sys.platform, ver=sys.version_info)\n"
            "_ = ns.modules\n"
            "_ = re.compile(r'abc')\n"
        )
        res = pae.extract_policy_bindings(scoped_src, target_names={"X"})
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.values["X"], ("a",))

    def test_manifest_allow_pure_defs_accepts_helper_functions(self) -> None:
        src = (
            "from dataclasses import dataclass\n"
            "@dataclass(frozen=True)\n"
            "class ProtectedPackageBoundary:\n"
            "    included_subtree_globs: tuple[str, ...]\n"
            "\n"
            "RETIRED_PATHS = frozenset({'src/old.py'})\n"
            "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(\n"
            "    included_subtree_globs=('src/core/**',),\n"
            ")\n"
            "\n"
            "def is_retired(path: str) -> bool:\n"
            "    return path in RETIRED_PATHS\n"
        )
        res = pae.extract_manifest_globs(src)
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.globs["RETIRED_PATHS"], frozenset({"src/old.py"}))
        self.assertEqual(
            res.globs["VERIFIER_SELF_MODIFICATION_GLOBS"],
            frozenset({"src/core/**"}),
        )

    def test_strict_manifest_rejects_mutable_targets_and_impure_bodies(self) -> None:
        bad_cases = (
            (
                "strict_mutable_target_with_helper",
                "mutable target(s) ['RETIRED_PATHS']",
                "RETIRED_PATHS = ['src/old.py']\n"
                "def is_retired(p: str) -> bool:\n    return False\n",
            ),
            (
                "strict_helper_mutates_target",
                "mutation of 'RETIRED_PATHS'",
                "RETIRED_PATHS = frozenset({'src/old.py'})\n"
                "def evil() -> None:\n    RETIRED_PATHS.clear()\n",
            ),
            (
                "strict_helper_return_globals",
                "dynamic namespace reference 'globals' is forbidden",
                "RETIRED_PATHS = frozenset({'src/old.py'})\n"
                "def evil() -> object:\n    return globals()\n",
            ),
            (
                "strict_record_method_imports_builtins",
                "import of 'builtins' is forbidden",
                "class ProtectedPackageBoundary:\n"
                "    included_subtree_globs: tuple[str, ...]\n"
                "    def bad(self) -> None:\n        import builtins\n"
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('src/**',))\n",
            ),
            (
                "record_call_on_non_boundary_key",
                "expected str sequence/set, got PolicyRecordCall",
                "RETIRED_PATHS = ProtectedPackageBoundary(('src/**',))\n",
            ),
            (
                "mapping_on_non_boundary_key",
                "expected str sequence/set, got mappingproxy",
                "RETIRED_PATHS = {'included_subtree_globs': ('src/**',)}\n",
            ),
        )
        for label, expected, src in bad_cases:
            with self.subTest(label=label):
                res = pae.extract_manifest_globs(src)
                self.assertFalse(res.ok, f"Expected failure for {label}")
                self.assertIn(expected, _error_text(res.errors))

    def test_mutable_target_errors_name_the_target(self) -> None:
        res = pae.extract_policy_bindings(
            "X = ['a']\ndef helper():\n    pass\n", target_names={"X"}
        )
        self.assertFalse(res.ok)
        self.assertIn("mutable target(s) ['X']", _error_text(res.errors))

    def test_pep695_type_params_and_type_alias(self) -> None:
        if sys.version_info < (3, 12):
            self.skipTest("PEP 695 requires Python 3.12+")
        bad_fn = "def f[T: exec('X=2')](x: T) -> T:\n    return x\nX = 1\n"
        res_fn = pae.extract_policy_bindings(bad_fn, target_names={"X"})
        self.assertFalse(res_fn.ok)
        self.assertIn("exec", _error_text(res_fn.errors))

        bad_alias = "type X = int\n"
        res_alias = pae.extract_policy_bindings(bad_alias, target_names={"X"})
        self.assertFalse(res_alias.ok)
        self.assertIn("type alias of 'X'", _error_text(res_alias.errors))

        ok_fn = "__PURE_ZERO_IO__ = True\ndef f[T: int](x: T) -> T:\n    return x\n"
        self.assertTrue(pae.extract_module_ratchet_markers(ok_fn).ok)

    def test_deep_statement_nesting_fails_closed(self) -> None:
        depth = pat.MAX_AST_EVAL_DEPTH + 2
        lines = [f"{'    ' * i}if True:" for i in range(depth)]
        lines.append(f"{'    ' * depth}pass")
        lines.append("X = 1")
        res = pae.extract_policy_bindings("\n".join(lines) + "\n", target_names={"X"})
        self.assertFalse(res.ok)
        self.assertIn("statement nesting depth exceeds limit", _error_text(res.errors))

    def test_live_architecture_policies_and_all_src_modules(self) -> None:
        ap_path = REPO_ROOT / "src/core/architecture_policies.py"
        ap_res = pae.extract_policy_bindings(
            ap_path.read_text(encoding="utf-8"),
            filename="src/core/architecture_policies.py",
            target_names=pat.ARCH_POLICY_TARGET_NAMES,
            strict_statements=True,
        )
        self.assertTrue(ap_res.ok, ap_res.errors)
        src_files = sorted((REPO_ROOT / "src").rglob("*.py"))
        self.assertGreater(len(src_files), 0)
        for path in src_files:
            rel = str(path.relative_to(REPO_ROOT))
            with self.subTest(rel=rel):
                res = pae.extract_module_ratchet_markers(
                    path.read_text(encoding="utf-8"), filename=rel
                )
                self.assertTrue(res.ok, res.errors)

    def test_record_call_argument_validation(self) -> None:
        base_def = (
            "class ProtectedPackageBoundary:\n"
            "    included_subtree_globs: tuple[str, ...]\n"
            "    extra: str = 'ok'\n"
        )
        bad_calls = (
            (
                "takes at most 2 positional",
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',), 'b', 'c')\n",
            ),
            (
                "unexpected keyword arg",
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(bogus=('a',))\n",
            ),
            (
                "multiple values for 'included_subtree_globs'",
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(\n"
                "    ('a',), included_subtree_globs=('b',)\n"
                ")\n",
            ),
            (
                "missing required arg",
                "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary()\n",
            ),
            (
                "unexpected mapping key",
                "VERIFIER_SELF_MODIFICATION_GLOBS = {'bogus': ('a',)}\n",
            ),
            (
                "mapping missing 'included_subtree_globs'",
                "VERIFIER_SELF_MODIFICATION_GLOBS = {'extra': 'ok'}\n",
            ),
        )
        for expected, call_line in bad_calls:
            with self.subTest(expected=expected):
                res = pae.extract_manifest_globs(base_def + call_line)
                self.assertFalse(res.ok)
                self.assertIn(expected, _error_text(res.errors))

    def test_object_dunder_setattr_and_delattr_mutate_frozen_targets(self) -> None:
        """Rejects unbound object.__setattr__/__delattr__ targeting frozen policy values."""
        # Top-level mutation of a frozen policy record in non-strict mode must fail closed.
        for call_src in (
            "object.__setattr__(POL, 'included_subtree_globs', ('b',))\n",
            "object.__delattr__(POL, 'included_subtree_globs')\n",
        ):
            with self.subTest(mode="top_level", call_src=call_src.strip()):
                src = (
                    "from dataclasses import dataclass\n"
                    "@dataclass(frozen=True)\n"
                    "class ProtectedPackageBoundary:\n"
                    "    included_subtree_globs: tuple[str, ...]\n"
                    "POL = ProtectedPackageBoundary(('a',))\n"
                    + call_src
                )
                res = pae.extract_policy_bindings(src, target_names={"POL"})
                self.assertFalse(res.ok)
                self.assertIn("POL", _error_text(res.errors))

        # Helper-body mutation of a strict manifest target must also fail closed.
        for call_src in (
            "    object.__setattr__(VERIFIER_SELF_MODIFICATION_GLOBS, 'included_subtree_globs', ())\n",
            "    object.__delattr__(VERIFIER_SELF_MODIFICATION_GLOBS, 'included_subtree_globs')\n",
        ):
            with self.subTest(mode="strict_helper", call_src=call_src.strip()):
                src = (
                    "from dataclasses import dataclass\n"
                    "@dataclass(frozen=True)\n"
                    "class ProtectedPackageBoundary:\n"
                    "    included_subtree_globs: tuple[str, ...]\n"
                    "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n"
                    "def helper():\n"
                    + call_src
                )
                res = pae.extract_manifest_globs(src)
                self.assertFalse(res.ok)
                self.assertIn("VERIFIER_SELF_MODIFICATION_GLOBS", _error_text(res.errors))

        # Legitimate `object.__setattr__(self, ...)` inside `__post_init__` stays allowed.
        ok_src = (
            "from dataclasses import dataclass\n"
            "@dataclass(frozen=True)\n"
            "class ProtectedPackageBoundary:\n"
            "    included_subtree_globs: tuple[str, ...]\n"
            "    def __post_init__(self):\n"
            "        object.__setattr__(self, 'included_subtree_globs', tuple(self.included_subtree_globs))\n"
            "VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(('a',))\n"
        )
        ok_res = pae.extract_manifest_globs(ok_src)
        self.assertTrue(ok_res.ok, ok_res.errors)


if __name__ == "__main__":
    unittest.main()
