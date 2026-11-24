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
"""Unit tests for pure zero-I/O `core.architecture_*` modules (100% cov)."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
import sys
from types import MappingProxyType
import unittest

from core import architecture_policies as ap
from core.architecture_ast import (
    CanonicalModuleResolver,
    DEFAULT_SEARCH_ROOTS,
    _strip_search_root,
    analyze_python_source,
)
from core.architecture_eval import (
    PolicyEvalOptions,
    eval_pure_policy_ast,
    extract_literal_ratchet_spec,
    extract_module_policy_markers,
    extract_package_all_exports,
    single_target_assignment,
)
from core.architecture_types import (
    DEFAULT_MAX_FILE_LOC,
    FileAstReport,
    LayerImportPolicy,
    ModulePolicyMarkers,
    PolicyAstNodeError,
    ResolvedImportEdge,
    _freeze_str_map,
    assert_exact_ratchet_tightness,
    find_ceiling_violations,
    find_exact_ratchet_mismatches,
    find_oversized_file_violations,
    validate_and_build_layer_import_policy,
)
from core.architecture_validators import (
    _module_dotted_from_rel,
    find_non_docstring_token_hits,
    policy_matches_file,
    validate_layer_imports,
    validate_pure_zero_io_module,
)
import testlib

_MIN_STDLIB = sys.stdlib_module_names


class ArchitectureTypesAndImmutabilityTest(unittest.TestCase):
    """Tests frozen dataclasses, deep immutability, and ratchet math."""

    def test_layer_import_policy_deep_freezes_containers(self) -> None:
        policy = LayerImportPolicy(
            policy_id="demo",
            path_prefixes=["src/demo/"],  # type: ignore[arg-type]
            exact_paths={"demo.py"},  # type: ignore[arg-type]
            excluded_prefixes=["src/demo/skip/"],  # type: ignore[arg-type]
            excluded_exact_paths={"src/demo/x.py"},  # type: ignore[arg-type]
            allowed_top_level={"core"},  # type: ignore[arg-type]
            forbidden_top_level={"yaml"},  # type: ignore[arg-type]
            scoped_optional_top_level={"a.py": ["yaml"]
                                      },  # type: ignore[dict-item]
            scoped_dotted_allowlists={"lib": ["lib.a"]
                                     },  # type: ignore[dict-item]
            inherits_scoped_dotted_from=["p1"],  # type: ignore[arg-type]
            forbidden_dotted_prefixes={"lib.bad"},  # type: ignore[arg-type]
        )
        self.assertIsInstance(policy.path_prefixes, tuple)
        self.assertIsInstance(policy.exact_paths, frozenset)
        self.assertIsInstance(policy.excluded_prefixes, tuple)
        self.assertIsInstance(policy.excluded_exact_paths, frozenset)
        self.assertIsInstance(policy.allowed_top_level, frozenset)
        self.assertIsInstance(policy.forbidden_top_level, frozenset)
        self.assertIsInstance(policy.scoped_optional_top_level,
                              MappingProxyType)
        self.assertIsInstance(policy.scoped_optional_top_level["a.py"],
                              frozenset)
        self.assertIsInstance(policy.scoped_dotted_allowlists, MappingProxyType)
        with self.assertRaises(FrozenInstanceError):
            policy.policy_id = "changed"  # type: ignore[misc]
        with self.assertRaises(TypeError):
            policy.scoped_optional_top_level["b.py"] = frozenset(
            )  # type: ignore[index]

    def test_freeze_str_map_rejects_bare_string_value(self) -> None:
        with self.assertRaises(TypeError):
            _freeze_str_map({"bad.py": "yaml"})  # type: ignore[dict-item]

    def test_policy_module_tables_are_immutable_and_sorted(self) -> None:
        for table in (
                ap.AUTHORIZED_ADAPTER_CEILING_CAPS,
                ap.RAW_SUBPROCESS_CEILINGS,
                ap.SYS_PATH_MUTATION_CEILINGS,
                ap.LIBRARY_EXIT_CEILINGS,
                ap.ALL_EXIT_CEILINGS,
                ap.OVERSIZED_LEGACY_FILE_MAX_LOC,
        ):
            self.assertIsInstance(table, MappingProxyType)
            keys = list(table.keys())
            self.assertEqual(keys, sorted(keys))
            with self.assertRaises(TypeError):
                table["new.py"] = 1  # type: ignore[index]
        self.assertIsInstance(ap.LAYER_IMPORT_POLICIES, tuple)
        self.assertIsInstance(ap.LEGACY_UNRATCHETED_LIB_MODULES, frozenset)
        self.assertIsInstance(ap.LEGACY_SOURCE_DIRECTORY_IMPORTERS, frozenset)
        self.assertIsInstance(ap.RETIRED_PATHS, frozenset)
        self.assertTrue(ap.__PURE_ZERO_IO__)
        self.assertLessEqual(
            sum(ap.RAW_SUBPROCESS_CEILINGS.values()),
            ap.AUTHORIZED_ADAPTER_CEILING_CAPS["RAW_SUBPROCESS_CEILINGS"],
        )
        self.assertLessEqual(
            sum(ap.SYS_PATH_MUTATION_CEILINGS.values()),
            ap.AUTHORIZED_ADAPTER_CEILING_CAPS["SYS_PATH_MUTATION_CEILINGS"],
        )
        self.assertLessEqual(
            sum(ap.LIBRARY_EXIT_CEILINGS.values()),
            ap.AUTHORIZED_ADAPTER_CEILING_CAPS["LIBRARY_EXIT_CEILINGS"],
        )
        self.assertLessEqual(
            sum(ap.ALL_EXIT_CEILINGS.values()),
            ap.AUTHORIZED_ADAPTER_CEILING_CAPS["ALL_EXIT_CEILINGS"],
        )

    def test_edge_marker_report_dataclasses_are_frozen(self) -> None:
        edge = ResolvedImportEdge(
            source_rel_path="a.py",
            lineno=1,
            canonical_target_paths=["src/b.py"],  # type: ignore[arg-type]
            base_module="b",
            symbol_qualified_modules={"b.x"},  # type: ignore[arg-type]
        )
        self.assertIsInstance(edge.canonical_target_paths, tuple)
        self.assertIsInstance(edge.symbol_qualified_modules, frozenset)
        markers = ModulePolicyMarkers(
            pure_zero_io=True,
            forbidden_dotted_imports=["lib.x"],  # type: ignore[arg-type]
        )
        self.assertIsInstance(markers.forbidden_dotted_imports, tuple)
        report = FileAstReport(
            rel_path="a.py",
            subprocess_lines=[3],  # type: ignore[arg-type]
            imported_modules={"os"},  # type: ignore[arg-type]
        )
        self.assertEqual(report.subprocess_lines, (3,))
        self.assertEqual(report.imported_modules, frozenset({"os"}))

    def test_find_ceiling_violations_and_exact_ratchet_tightness(self) -> None:
        hits = find_ceiling_violations(
            {
                "empty.py": [],
                "ok.py": [1],
                "bad.py": [10, 20]
            },
            {
                "ok.py": 1,
                "bad.py": 1
            },
            category="raw call",
            remediation="Use helper.",
        )
        self.assertEqual(len(hits), 1)
        self.assertIn("bad.py: found 2 raw call at L10, L20", hits[0])

        # Exact match passes cleanly.
        assert_exact_ratchet_tightness(
            {
                "a.py": 2,
                "zero.py": 0
            },
            {"a.py": 2},
            {"a.py", "zero.py"},
            category="exit",
            remediation="Fix exit.",
        )

        # Zero ceiling, orphaned file, slack (partial and total), regression.
        mismatches = find_exact_ratchet_mismatches(
            {
                "slack.py": 1,
                "over.py": 3,
                "unlisted.py": 1,
                "zero_act.py": 0
            },
            {
                "bad_zero.py": 0,
                "deleted.py": 2,
                "gone_count.py": 1,
                "slack.py": 2,
                "over.py": 2,
            },
            {
                "bad_zero.py", "gone_count.py", "slack.py", "over.py",
                "unlisted.py", "zero_act.py"
            },
            category="subprocess",
            remediation="Inject ProcessRunner.",
        )
        text = "\n".join(mismatches)
        self.assertIn("bad_zero.py: stale subprocess ceiling 0", text)
        self.assertIn("deleted.py: orphaned subprocess ceiling 2", text)
        self.assertIn("gone_count.py: un-tightened subprocess slack", text)
        self.assertIn("delete entry", text)
        self.assertIn("slack.py: un-tightened subprocess slack", text)
        self.assertIn("tighten ceiling to 1", text)
        self.assertIn("over.py: found 3 subprocess (ceiling 2)", text)
        self.assertIn("unlisted.py: found 1 subprocess (ceiling 0)", text)
        with self.assertRaises(AssertionError):
            assert_exact_ratchet_tightness(
                {"a.py": 1},
                {"a.py": 2},
                {"a.py"},
                category="subprocess",
                remediation="Tighten.",
            )

    def test_oversized_file_loc_is_monotonic_without_slack_failures(
        self,) -> None:
        legacy = {"big.py": 900, "shrunk.py": 600, "deleted.py": 700}
        # Shrinking below cap or deleting legacy file MUST pass.
        self.assertEqual(
            find_oversized_file_violations(
                {
                    "big.py": 900,
                    "shrunk.py": 300,
                    "new.py": DEFAULT_MAX_FILE_LOC
                },
                legacy,
            ),
            [],
        )
        errs = find_oversized_file_violations(
            {
                "big.py": 901,
                "new.py": 481
            },
            legacy,
        )
        self.assertEqual(len(errs), 2)
        self.assertIn("legacy cap 900", errs[0])
        self.assertIn("max cap 480", errs[1])


class PurePolicyAstEvalTest(unittest.TestCase):
    """Tests `eval_pure_policy_ast`, `extract_literal_ratchet_spec`, markers."""

    def _expr(self, code: str) -> ast.AST:
        node = ast.parse(code, mode="eval").body
        return node

    def test_eval_pure_policy_ast_accepts_literals_and_constructors(
        self,) -> None:
        self.assertEqual(eval_pure_policy_ast(self._expr("'hi'")), "hi")
        self.assertEqual(eval_pure_policy_ast(self._expr("42")), 42)
        self.assertEqual(eval_pure_policy_ast(self._expr("3.5")), 3.5)
        self.assertIsNone(eval_pure_policy_ast(self._expr("None")))
        self.assertEqual(eval_pure_policy_ast(self._expr("+5")), 5)
        self.assertEqual(eval_pure_policy_ast(self._expr("-7")), -7)
        self.assertEqual(eval_pure_policy_ast(self._expr("(1, [2, 3])")),
                         (1, [2, 3]))
        self.assertEqual(eval_pure_policy_ast(self._expr("{'a', 'b'}")),
                         {"a", "b"})
        self.assertEqual(eval_pure_policy_ast(self._expr("{'k': 1}")), {"k": 1})
        self.assertEqual(eval_pure_policy_ast(self._expr("frozenset()")),
                         frozenset())
        self.assertEqual(eval_pure_policy_ast(self._expr("frozenset({'a'})")),
                         frozenset({"a"}))
        self.assertEqual(eval_pure_policy_ast(self._expr("tuple()")), ())
        self.assertEqual(eval_pure_policy_ast(self._expr("tuple(['a', 'b'])")),
                         ("a", "b"))
        mp = eval_pure_policy_ast(self._expr("MappingProxyType({'x': 1})"))
        self.assertIsInstance(mp, MappingProxyType)
        self.assertEqual(mp["x"], 1)
        mp2 = eval_pure_policy_ast(
            self._expr("types.MappingProxyType({'y': 2})"))
        self.assertIsInstance(mp2, MappingProxyType)
        self.assertEqual(mp2["y"], 2)
        pol = eval_pure_policy_ast(
            self._expr(
                "LayerImportPolicy(policy_id='p', path_prefixes=('src/',))"))
        self.assertEqual(pol.policy_id, "p")
        self.assertEqual(
            eval_pure_policy_ast(self._expr("REF"), env={"REF": 99}), 99)

    def test_eval_pure_policy_ast_rejects_unsafe_nodes(self) -> None:
        bad_exprs = (
            "b'bytes'",
            "-True",
            "eval('1')",
            "frozenset(*x)",
            "frozenset(**x)",
            "frozenset(a=1)",
            "frozenset('abc')",
            "frozenset(123)",
            "MappingProxyType()",
            "MappingProxyType([1, 2])",
            "{**x}",
            "UNKNOWN_SYM",
            "{'a'} | {'b'}",
            "[i for i in (1, 2)]",
            "obj.attr()",
        )
        for expr in bad_exprs:
            with self.subTest(expr=expr):
                with self.assertRaises(ValueError):
                    eval_pure_policy_ast(self._expr(expr), env={"x": {}})

    def test_extract_literal_ratchet_spec_handles_assign_and_annassign(
        self,) -> None:
        src = ("from typing import Final\n"
               "def helper(): pass\n"
               "a, b = 1, 2\n"
               "NO_VAL: int\n"
               "lower_skip = helper()\n"
               "DYN_SKIP = helper()\n"
               "BASE: Final[frozenset[str]] = frozenset({'src/lib/old.py'})\n"
               "POL = LayerImportPolicy(policy_id='x', "
               "excluded_exact_paths=BASE)\n"
               "__PURE_ZERO_IO__: Final[bool] = True\n")
        spec = extract_literal_ratchet_spec(
            src,
            target_names=frozenset({"BASE", "POL", "__PURE_ZERO_IO__"}),
        )
        self.assertEqual(spec["BASE"], frozenset({"src/lib/old.py"}))
        self.assertEqual(spec["POL"].excluded_exact_paths,
                         frozenset({"src/lib/old.py"}))
        self.assertTrue(spec["__PURE_ZERO_IO__"])

        with self.assertRaises(ValueError) as ctx:
            extract_literal_ratchet_spec(
                "BAD: Final[set[str]] = {'a'} | {'b'}\n",
                filename="bad.py",
            )
        self.assertIn("bad.py:L1:BAD", str(ctx.exception))

    def test_extract_module_policy_markers_and_package_exports(self) -> None:
        src = ("__PURE_ZERO_IO__: Final[bool] = True\n"
               "__GATE_CLOSURE_ENTRYPOINT__ = True\n"
               "__FORBIDDEN_DOTTED_IMPORTS__ = ('lib.z', 'lib.a')\n"
               "EMPTY: int\n")
        markers = extract_module_policy_markers(ast.parse(src))
        self.assertTrue(markers.pure_zero_io)
        self.assertTrue(markers.gate_closure_entrypoint)
        self.assertEqual(markers.forbidden_dotted_imports, ("lib.a", "lib.z"))

        for bad in (
                "__PURE_ZERO_IO__ = 'yes'\n",
                "__GATE_CLOSURE_ENTRYPOINT__ = 1\n",
                "__FORBIDDEN_DOTTED_IMPORTS__ = 'lib.a'\n",
        ):
            with self.assertRaises(ValueError):
                extract_module_policy_markers(ast.parse(bad), filename="m.py")

        self.assertEqual(
            extract_package_all_exports("__all__ = ['get_logger', 'setup']\n"),
            frozenset({"get_logger", "setup"}),
        )
        self.assertEqual(
            extract_package_all_exports(
                "__all__: tuple[str, ...] = ('one',)\n"),
            frozenset({"one"}),
        )
        self.assertEqual(extract_package_all_exports("X = 1\n"), frozenset())


class CanonicalModuleResolverAndAstTest(unittest.TestCase):
    """Tests multi-root module resolution and AST report extraction."""

    def setUp(self) -> None:
        self.index = frozenset({
            "install.py",
            "src/core/__init__.py",
            "src/core/git.py",
            "src/commands/__init__.py",
            "src/commands/source_directory.py",
            "src/lib/__init__.py",
            "src/lib/path_utils.py",
            "src/lib/perf/__init__.py",
            "src/lib/perf/adb.py",
            "workflows/yaml_runner.py",
            "workflows/core/__init__.py",
            "workflows/core/steps.py",
        })
        self.resolver = CanonicalModuleResolver(self.index)

    def test_strip_search_root_and_search_roots_property(self) -> None:
        self.assertEqual(self.resolver.search_roots, DEFAULT_SEARCH_ROOTS)
        self.assertEqual(_strip_search_root("install.py", DEFAULT_SEARCH_ROOTS),
                         (".", ("install.py",)))
        self.assertEqual(
            _strip_search_root("src/core/git.py", DEFAULT_SEARCH_ROOTS),
            ("src", ("core", "git.py")),
        )
        self.assertEqual(self.resolver.resolve_module_path(""), ())
        self.assertEqual(self.resolver.resolve_module_path("<dyn>"), ())

    def test_resolves_absolute_bare_workflow_and_src_prefix(self) -> None:
        node_imp = ast.parse("import src.core.git, core.git").body[0]
        edges = self.resolver.resolve_node("src/lib/x.py", node_imp)
        self.assertTrue(edges[0].is_src_prefixed)
        self.assertEqual(edges[0].canonical_target_paths, ("src/core/git.py",))
        self.assertFalse(edges[1].is_src_prefixed)
        self.assertEqual(edges[1].canonical_target_paths, ("src/core/git.py",))

        node_from_src = ast.parse(
            "from src.commands import source_directory").body[0]
        e_src = self.resolver.resolve_node("x.py", node_from_src)[0]
        self.assertTrue(e_src.is_src_prefixed)
        self.assertIn("src/commands/__init__.py", e_src.canonical_target_paths)

        src_only_resolver = CanonicalModuleResolver(self.index,
                                                    search_roots=("src",))
        e_src_only = src_only_resolver.resolve_node("x.py", node_from_src)[0]
        self.assertIn("src/commands/__init__.py",
                      e_src_only.canonical_target_paths)
        e_imp_src = src_only_resolver.resolve_node(
            "x.py",
            ast.parse("import src.core.git").body[0])[0]
        self.assertEqual(e_imp_src.canonical_target_paths, ("src/core/git.py",))

        node_wf = ast.parse("from yaml_runner import run").body[0]
        e_wf = self.resolver.resolve_node("workflows/a.py", node_wf)[0]
        self.assertEqual(e_wf.canonical_target_paths,
                         ("workflows/yaml_runner.py",))

        node_sym = ast.parse("from commands import source_directory").body[0]
        e_sym = self.resolver.resolve_node("src/__main__.py", node_sym)[0]
        self.assertIn("src/commands/source_directory.py",
                      e_sym.canonical_target_paths)

    def test_resolves_relative_imports_with_and_without_module(self) -> None:
        # `from . import path_utils` (`node.module is None`).
        n1 = ast.parse("from . import path_utils").body[0]
        e1 = self.resolver.resolve_node("src/lib/__init__.py", n1)
        self.assertEqual(e1[0].base_module, "lib")
        self.assertEqual(e1[0].symbol_qualified_modules,
                         frozenset({"lib.path_utils"}))
        self.assertEqual(e1[0].canonical_target_paths,
                         ("src/lib/path_utils.py",))

        # `from . import *`
        n_star = ast.parse("from . import *").body[0]
        e_star = self.resolver.resolve_node("src/lib/path_utils.py", n_star)
        self.assertTrue(e_star[0].is_wildcard)
        self.assertEqual(e_star[0].base_module, "lib")

        # `from .. import commands` climbing out of `src/lib/` to `src/`.
        n2 = ast.parse("from .. import commands").body[0]
        e2 = self.resolver.resolve_node("src/lib/path_utils.py", n2)
        self.assertEqual(e2[0].base_module, "commands")
        self.assertEqual(e2[0].canonical_target_paths,
                         ("src/commands/__init__.py",))

        # `from ..commands import source_directory`
        n3 = ast.parse("from ..commands import source_directory").body[0]
        e3 = self.resolver.resolve_node("src/lib/path_utils.py", n3)
        self.assertEqual(e3[0].base_module, "commands")
        self.assertIn("src/commands/source_directory.py",
                      e3[0].canonical_target_paths)

        # Escaping past package root fails closed with `<relative-escape>`.
        n4 = ast.parse("from ...bad import x").body[0]
        e4 = self.resolver.resolve_node("src/lib/path_utils.py", n4)
        self.assertTrue(e4[0].base_module.startswith("<relative-escape>"))

    def test_analyze_python_source_tracks_aliases_and_type_checking(
        self,) -> None:
        src = ("from typing import TYPE_CHECKING\n"
               "import typing\n"
               "import importlib as il\n"
               "import importlib.util\n"
               "import importlib.util as iu\n"
               "from importlib import import_module as im, util as ilu\n"
               "import builtins as bi\n"
               "from builtins import __import__ as d_imp\n"
               "import subprocess as sp\n"
               "from subprocess import Popen as p_open\n"
               "import sys as s\n"
               "import os as o\n"
               "from sys import exit as s_exit\n"
               "if TYPE_CHECKING:\n"
               "    import core.git\n"
               "else:\n"
               "    import json\n"
               "if typing.TYPE_CHECKING:\n"
               "    from commands import source_directory\n"
               "if 1 == 1:\n"
               "    import math\n"
               "def f():\n"
               "    sp.run(['a'], text=True, encoding=None)\n"
               "    p_open(['a'], universal_newlines=True, encoding='utf-8')\n"
               "    s.path[0] = '/x'\n"
               "    s.path = []\n"
               "    s.path += ['/y']\n"
               "    s.path.insert(0, '/z')\n"
               "    s.exit(1)\n"
               "    o._exit(2)\n"
               "    s_exit(3)\n"
               "    il.import_module('x')\n"
               "    il.util.spec_from_file_location('x', 'y')\n"
               "    iu.spec_from_file_location('x', 'y')\n"
               "    ilu.spec_from_file_location('x', 'y')\n"
               "    im('x')\n"
               "    bi.__import__('x')\n"
               "    d_imp('x')\n"
               "    il.reload(object)\n")
        rep = analyze_python_source(src,
                                    rel_path="a.py",
                                    resolver=self.resolver)
        self.assertEqual(len(rep.subprocess_lines), 2)
        self.assertEqual(len(rep.unencoded_text_lines), 1)
        self.assertEqual(len(rep.sys_path_lines), 4)
        self.assertEqual(len(rep.exit_lines), 3)
        # il.reload does NOT trigger a dynamic import line.
        self.assertEqual(len(rep.dynamic_import_lines), 7)
        tc_edges = [e for e in rep.import_edges if e.in_type_checking]
        self.assertEqual(len(tc_edges), 2)


class LayerAndZeroIoValidatorsTest(unittest.TestCase):
    """Tests layer-import, pure zero-I/O, and non-docstring token checks."""

    def test_policy_matches_and_module_dotted_helpers(self) -> None:
        pol = LayerImportPolicy(
            policy_id="p",
            path_prefixes=("src/lib/",),
            exact_paths=frozenset({"install.py"}),
            excluded_prefixes=("src/lib/formal/",),
            excluded_exact_paths=frozenset({"src/lib/old.py"}),
        )
        self.assertFalse(policy_matches_file(pol, "src/lib/old.py"))
        self.assertFalse(policy_matches_file(pol, "src/lib/formal/x.py"))
        self.assertTrue(policy_matches_file(pol, "install.py"))
        self.assertTrue(policy_matches_file(pol, "src/lib/new.py"))
        self.assertFalse(policy_matches_file(pol, "src/commands/a.py"))

        self.assertIsNone(_module_dotted_from_rel("other/a.py", "lib"))
        self.assertIsNone(_module_dotted_from_rel("src/lib/__init__.py", "lib"))
        self.assertEqual(
            _module_dotted_from_rel("src/lib/sub/__init__.py", "lib"),
            "lib.sub",
        )
        self.assertEqual(
            _module_dotted_from_rel("src/lib/clean.py", "lib"),
            "lib.clean",
        )

    def test_validate_layer_imports_covers_all_violation_branches(self) -> None:
        p_l2 = LayerImportPolicy(
            policy_id="layer2",
            path_prefixes=("src/lib/",),
            excluded_prefixes=("src/lib/formal/",),
            excluded_exact_paths=frozenset({"src/lib/legacy.py"}),
            allowed_top_level=frozenset({"core", "lib"}),
            forbidden_top_level=frozenset({"commands"}),
            derive_self_dotted_package="lib",
            forbidden_dotted_prefixes=frozenset({"lib.formal"}),
            min_matched_files=1,
        )
        p_opt = LayerImportPolicy(
            policy_id="empty_opt",
            path_prefixes=("src/lib/future/",),
            allow_empty_until_present=True,
            min_matched_files=5,
        )
        p_small = LayerImportPolicy(
            policy_id="too_small",
            path_prefixes=("src/lib/none/",),
            min_matched_files=2,
            inherits_scoped_dotted_from=("missing_parent",),
        )
        p_l3 = LayerImportPolicy(
            policy_id="layer3",
            path_prefixes=("src/lib/formal/",),
            allowed_top_level=frozenset({"core", "lib"}),
            inherits_scoped_dotted_from=("layer2",),
            scoped_dotted_allowlists=MappingProxyType({
                "lib": frozenset({"lib.formal"}),
            }),
        )
        reports = {
            "src/lib/__init__.py":
                analyze_python_source("from lib.good import fn\n",
                                      "src/lib/__init__.py"),
            "src/lib/good.py":
                analyze_python_source(
                    "from lib import get_logger\n"
                    "from lib import legacy\n"
                    "from lib import *\n"
                    "import lib\n"
                    "import src.core\n"
                    "import commands.foo\n"
                    "import third_party_x\n"
                    "from lib.formal import bar\n"
                    "__import__('x')\n",
                    "src/lib/good.py",
                ),
            "src/lib/formal/check.py":
                analyze_python_source(
                    "__FORBIDDEN_DOTTED_IMPORTS__ = ('lib.formal.banned',)\n"
                    "from lib import get_logger\n"
                    "from lib.formal.banned import y\n"
                    "__import__('y')\n",
                    "src/lib/formal/check.py",
                ),
        }
        errs = validate_layer_imports(
            reports,
            (p_l2, p_opt, p_small, p_l3),
            _MIN_STDLIB,
            authorized_dynamic_paths=frozenset({"src/lib/formal/check.py"}),
            package_exports={"lib": frozenset({"get_logger"})},
        )
        joined = "\n".join(errs)
        self.assertIn("disallowed dotted import 'lib.legacy'", joined)
        self.assertIn("wildcard import from restricted package 'lib'", joined)
        self.assertIn("bare 'import lib' is forbidden", joined)
        self.assertIn("forbidden 'src.*' import 'src.core'", joined)
        self.assertIn("forbidden top-level import 'commands'", joined)
        self.assertIn("disallowed top-level import 'third_party_x'", joined)
        self.assertIn("forbidden dotted prefix 'lib.formal'", joined)
        self.assertIn("unauthorized dynamic import", joined)
        self.assertIn("too_small' matched 0 file(s)", joined)
        self.assertIn("inherits unknown policy 'missing_parent'", joined)
        self.assertIn("__FORBIDDEN_DOTTED_IMPORTS__ prefix 'lib.formal.banned'",
                      joined)
        # `get_logger` is allowed and not flagged as disallowed.
        self.assertNotIn("lib.get_logger", joined)

    def test_validate_pure_zero_io_module_catches_io_and_respects_shadowing(
        self,) -> None:
        clean = ("from pathlib import PurePosixPath\n"
                 "import pathlib\n"
                 "def f(open, *eval, **exec):\n"
                 "    return (open(1), PurePosixPath('a/b'))\n"
                 "fn = lambda input, *a, **k: input(1)\n"
                 "def g():\n"
                 "    (compile, y) = (lambda x: x, 1)\n"
                 "    return compile(y)\n"
                 "async def h(x=1, *, kw=2):\n"
                 "    return x + kw\n")
        self.assertEqual(validate_pure_zero_io_module(clean, "clean.py"), [])

        bad = ("import os\n"
               "import pathlib as pl\n"
               "import builtins as bi\n"
               "from subprocess import run\n"
               "from pathlib import Path, PurePosixPath\n"
               "from builtins import open as o_fn\n"
               "@dec\n"
               "def bad_fn(x=open('a')):\n"
               "    pl.Path('x')\n"
               "    bi.eval('1')\n"
               "    o_fn('b')\n"
               "    eval('2')\n")
        errs = validate_pure_zero_io_module(bad, "bad.py")
        text = "\n".join(errs)
        self.assertIn("forbidden I/O import 'os'", text)
        self.assertIn("forbidden I/O import from 'subprocess'", text)
        self.assertIn("concrete pathlib 'Path'", text)
        self.assertIn("forbidden builtin import 'open'", text)
        self.assertIn("concrete pl.Path is forbidden", text)
        self.assertIn("bi.eval is forbidden", text)
        self.assertIn("forbidden builtin call o_fn()", text)
        self.assertIn("forbidden builtin call open()", text)
        self.assertIn("forbidden builtin call eval()", text)

    def test_find_non_docstring_token_hits_exempts_only_docstrings(
            self) -> None:
        src = ('"""Doc mentions _mock_name and FakeProcessRunner safely."""\n'
               '# Comment mentioning _mock_name is ignored.\n'
               'def fn(x):\n'
               '    """Function docstring mentioning _mock_name."""\n'
               '    return getattr(x, "_mock_name") or b"FakeProcessRunner"\n'
               'class FakeProcessRunner:\n'
               '    def m(self, _mock_name=1):\n'
               '        return self.assert_called(_mock_name=1)\n'
               'from foo import bar as _mock_name_alias\n')
        hits = find_non_docstring_token_hits(
            src,
            "sample.py",
            ("_mock_name", "FakeProcessRunner", "assert_called"),
        )
        hit_tokens = {tok for _, tok in hits}
        self.assertEqual(hit_tokens,
                         {"_mock_name", "FakeProcessRunner", "assert_called"})
        # Docstring lines 1 and 4 are NOT reported.
        hit_lines = {ln for ln, _ in hits}
        self.assertNotIn(1, hit_lines)
        self.assertNotIn(4, hit_lines)
        self.assertIn(5, hit_lines)

    def test_testlib_lazy_dir_and_unknown_attr(self) -> None:
        names = dir(testlib)
        self.assertIn("TempGitRepo", names)
        self.assertIn("WorkflowTestCase", names)
        with self.assertRaises(AttributeError):
            getattr(testlib, "_definitely_missing_symbol_")

    def test_zero_io_class_scope_isolation_and_bypass_hardening(self) -> None:
        # ClassDef method named `open` must NOT shadow module/sibling scopes.
        cls_src = ("class C:\n"
                   "    def open(self):\n"
                   "        return 1\n"
                   "    def leak(self):\n"
                   "        return open('x')\n"
                   "y = open('z')\n")
        cls_hits = validate_pure_zero_io_module(cls_src, "c.py")
        self.assertGreaterEqual(len(cls_hits), 2, cls_hits)

        # Lambda defaults, annotations, assign target sub-exprs, bare refs,
        # and pathlib submodule imports must all be caught.
        bypass_src = ("import pathlib._local\n"
                      "from pathlib._local import PurePosixPath\n"
                      "def ann(x: eval = 1) -> compile:\n"
                      "    return 1\n"
                      "fn = lambda x=open: x\n"
                      "ref = open\n"
                      "d = {}\n"
                      "d[exec] = 1\n")
        b_hits = validate_pure_zero_io_module(bypass_src, "b.py")
        joined = "\n".join(b_hits)
        self.assertIn("pathlib._local", joined)
        self.assertIn("eval", joined)
        self.assertIn("compile", joined)
        self.assertIn("open", joined)
        self.assertIn("exec", joined)

    def test_relative_escape_flagged_and_eval_type_error_wrapped(self) -> None:
        # Denylist-only policy still rejects `<relative-escape>`.
        policy = LayerImportPolicy(
            policy_id="deny_only",
            path_prefixes=("src/lib/",),
            forbidden_top_level=frozenset({"workflows"}),
        )
        resolver = CanonicalModuleResolver(frozenset({"src/lib/a.py"}))
        rep = analyze_python_source(
            "from ...workflows import core\n",
            "src/lib/a.py",
            resolver=resolver,
        )
        viols = validate_layer_imports({"src/lib/a.py": rep}, (policy,),
                                       _MIN_STDLIB)
        self.assertTrue(any("escapes package root" in v for v in viols), viols)

        # extract_literal_ratchet_spec wraps TypeError with filename/line/name.
        with self.assertRaisesRegex(ValueError, r"bad\.py:L1:BAD_SET"):
            extract_literal_ratchet_spec(
                "BAD_SET = frozenset([[1]])\n",
                filename="bad.py",
                target_names={"BAD_SET"},
            )

        # _module_dotted_from_rel empty-parts guard + ImportFrom.module token.
        self.assertIsNone(_module_dotted_from_rel("src/lib/.py", "lib"))
        tok_hits = find_non_docstring_token_hits(
            "from fake_mod._mock_name import helper\n",
            "imp.py",
            ("_mock_name",),
        )
        self.assertEqual(tok_hits, [(1, "_mock_name")])

    def test_unicode_paths_and_eval_error_diagnostics(self) -> None:
        # Non-ASCII UTF-8 path and string literals inside AST/validator scans.
        uni_rel = "src/lib/测试_🚀_é.py"
        uni_src = ("from core import errors\n"
                   "LABEL = 'café_日本語_🚀'\n"
                   "__FORBIDDEN_DOTTED_IMPORTS__ = ('lib.legacy_é',)\n")
        resolver = CanonicalModuleResolver(
            frozenset({uni_rel, "src/core/errors.py"}))
        rep = analyze_python_source(uni_src, uni_rel, resolver=resolver)
        self.assertEqual(rep.markers.forbidden_dotted_imports,
                         ("lib.legacy_é",))
        self.assertEqual(validate_pure_zero_io_module(uni_src, uni_rel), [])

        # Error diagnostics include offending call/allowed constructors & types.
        with self.assertRaisesRegex(ValueError,
                                    r"Unsupported policy call 'dict'.*allowed"):
            eval_pure_policy_ast(ast.parse("dict(a=1)", mode="eval").body)
        with self.assertRaisesRegex(ValueError, r"got str"):
            eval_pure_policy_ast(ast.parse("frozenset('x')", mode="eval").body)
        with self.assertRaisesRegex(ValueError, r"got int"):
            eval_pure_policy_ast(ast.parse("frozenset(1)", mode="eval").body)
        with self.assertRaisesRegex(ValueError, r"got 2 positional"):
            eval_pure_policy_ast(ast.parse("tuple([1], [2])", mode="eval").body)
        with self.assertRaisesRegex(ValueError, r"got list"):
            eval_pure_policy_ast(
                ast.parse("MappingProxyType([1])", mode="eval").body)
        with self.assertRaisesRegex(ValueError, r"got bool"):
            eval_pure_policy_ast(ast.parse("-True", mode="eval").body)

        # Reject non-str elements in __FORBIDDEN_DOTTED_IMPORTS__ & __all__.
        with self.assertRaisesRegex(ValueError, r"m\.py:L1:.*got int"):
            extract_module_policy_markers(
                ast.parse("__FORBIDDEN_DOTTED_IMPORTS__ = (1,)\n"), "m.py")
        with self.assertRaisesRegex(ValueError, r"a\.py:L1:__all__.*got int"):
            extract_package_all_exports("__all__ = 123\n", "a.py")
        with self.assertRaisesRegex(ValueError, r"a\.py:L1:__all__.*got int"):
            extract_package_all_exports("__all__ = ['ok', 42]\n", "a.py")
        with self.assertRaisesRegex(ValueError, r"p\.py:L1:__PURE_ZERO_IO__"):
            extract_module_policy_markers(
                ast.parse("__PURE_ZERO_IO__ = foo()\n"), "p.py")


class HardenedPolicyEvalOptionsAndValidationTest(unittest.TestCase):
    """Tests `PolicyEvalOptions`, `dict()` folding, freezing, and validator."""

    def _expr(self, code: str) -> ast.AST:
        return ast.parse(code, mode="eval").body

    def test_validate_and_build_layer_import_policy_branches(self) -> None:
        # Positional construction aligned with dataclass field order.
        pol = validate_and_build_layer_import_policy(
            ("demo", ("src/d/",), frozenset({"src/d/a.py"})),
            {"derive_self_dotted_package": "d"},
            lineno=7,
        )
        self.assertEqual(pol.policy_id, "demo")
        self.assertEqual(pol.path_prefixes, ("src/d/",))
        self.assertEqual(pol.exact_paths, frozenset({"src/d/a.py"}))
        self.assertEqual(pol.derive_self_dotted_package, "d")

        bad_cases: list[tuple[tuple[object, ...], dict[str, object], str]] = [
            (tuple(range(16)), {}, r"<= 15 positional args, got 16"),
            ((), {"unknown_kw": 1}, r"invalid LayerImportPolicy keyword"),
            (("p",), {"policy_id": "q"}, r"multiple values for 'policy_id'"),
            ((), {}, r"missing required 'policy_id'"),
            ((), {"policy_id": 123}, r"policy_id must be str, got int"),
            ((), {"policy_id": "p", "derive_self_dotted_package": None},
             r"derive_self_dotted_package must be str, got NoneType"),
            ((), {"policy_id": "p", "path_prefixes": "src/"},
             r"expects sequence/set of str, got str"),
            ((), {"policy_id": "p", "path_prefixes": (1,)},
             r"items must be str, got int"),
            ((), {"policy_id": "p", "scoped_optional_top_level": ["a"]},
             r"must be mapping, got list"),
            ((), {"policy_id": "p", "scoped_dotted_allowlists": {42: ("a",)}},
             r"key must be str, got int"),
            ((), {"policy_id": "p", "scoped_dotted_allowlists": {"a": "x"}},
             r"expects sequence/set of str, got str"),
            ((), {"policy_id": "p", "scoped_dotted_allowlists": {"a": (1,)}},
             r"items must be str, got int"),
            ((), {"policy_id": "p", "allow_stdlib": "yes"},
             r"allow_stdlib must be bool, got str"),
            ((), {"policy_id": "p", "allow_empty_until_present": 1},
             r"allow_empty_until_present must be bool, got int"),
            ((), {"policy_id": "p", "min_matched_files": True},
             r"min_matched_files must be int, got bool"),
            ((), {"policy_id": "p", "min_matched_files": "5"},
             r"min_matched_files must be int, got str"),
        ]
        for args, kwargs, pattern in bad_cases:
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(PolicyAstNodeError, pattern) as ctx:
                    validate_and_build_layer_import_policy(
                        args, kwargs, lineno=11)
                self.assertEqual(ctx.exception.lineno, 11)

    def test_dict_and_mutable_container_folding_and_errors(self) -> None:
        mut_opts = PolicyEvalOptions(allow_mutable_ctors=True)
        self.assertEqual(
            eval_pure_policy_ast(self._expr("dict()"), options=mut_opts), {})
        self.assertEqual(
            eval_pure_policy_ast(
                self._expr("dict([('k', 1), ['m', '测试_🚀']])"),
                options=mut_opts,
            ),
            {"k": 1, "m": "测试_🚀"},
        )
        self.assertEqual(
            eval_pure_policy_ast(
                self._expr("dict({'a': 1}, b=2)"), options=mut_opts),
            {"a": 1, "b": 2},
        )
        self.assertEqual(
            eval_pure_policy_ast(self._expr("list()"), options=mut_opts), [])
        self.assertEqual(
            eval_pure_policy_ast(
                self._expr("list((1, 2))"), options=mut_opts),
            [1, 2],
        )
        self.assertEqual(
            eval_pure_policy_ast(self._expr("set()"), options=mut_opts), set())
        self.assertEqual(
            eval_pure_policy_ast(
                self._expr("set([1, 2])"), options=mut_opts),
            {1, 2},
        )

        # Error messages include observed counts and offending entry type/length.
        with self.assertRaisesRegex(PolicyAstNodeError,
                                    r"at most 1 positional arg, got 2"):
            eval_pure_policy_ast(
                self._expr("dict({'a': 1}, {'b': 2})"), options=mut_opts)
        with self.assertRaisesRegex(PolicyAstNodeError, r"got int"):
            eval_pure_policy_ast(
                self._expr("dict(123)"), options=mut_opts)
        with self.assertRaisesRegex(PolicyAstNodeError, r"got str"):
            eval_pure_policy_ast(
                self._expr("dict(['xy'])"), options=mut_opts)
        with self.assertRaisesRegex(
                PolicyAstNodeError, r"got tuple of length 1"):
            eval_pure_policy_ast(
                self._expr("dict([('only_one',)])"), options=mut_opts)
        with self.assertRaisesRegex(
                PolicyAstNodeError, r"got list of length 3"):
            eval_pure_policy_ast(
                self._expr("dict([[1, 2, 3]])"), options=mut_opts)
        with self.assertRaisesRegex(
                PolicyAstNodeError, r"got 0 positional, 0 keyword"):
            eval_pure_policy_ast(self._expr("MappingProxyType()"))
        with self.assertRaisesRegex(
                PolicyAstNodeError, r"got 1 positional, 1 keyword"):
            eval_pure_policy_ast(
                self._expr("MappingProxyType({'a': 1}, k=2)"))
        with self.assertRaisesRegex(PolicyAstNodeError, r"unhashable key"):
            eval_pure_policy_ast(
                self._expr("dict([([1], 'v')])"), options=mut_opts)

        # Duplicate key rejection covers dict literal, dict() pairs, and kwargs.
        dup_opts = PolicyEvalOptions(
            allow_mutable_ctors=True, reject_duplicate_keys=True)
        for expr in (
            "{'a': 1, 'a': 2}",
            "dict([('a', 1), ('a', 2)])",
            "dict({'a': 1}, a=2)",
        ):
            with self.subTest(expr=expr):
                with self.assertRaisesRegex(PolicyAstNodeError, r"duplicate"):
                    eval_pure_policy_ast(self._expr(expr), options=dup_opts)

    def test_freeze_containers_preserves_native_hashability_checks(self) -> None:
        frozen_opts = PolicyEvalOptions(
            freeze_containers=True,
            allow_mutable_ctors=True,
            reject_duplicate_keys=True,
        )
        # Valid nested containers deep-freeze at exit.
        val = eval_pure_policy_ast(
            self._expr("{'k': [1, {'n': {2, 3}}]}"), options=frozen_opts)
        self.assertIsInstance(val, MappingProxyType)
        self.assertEqual(val["k"][0], 1)
        self.assertIsInstance(val["k"][1], MappingProxyType)
        self.assertEqual(val["k"][1]["n"], frozenset({2, 3}))

        # Valid mutable constructors freeze to immutable equivalents.
        self.assertEqual(
            eval_pure_policy_ast(self._expr("list([1, 2])"), options=frozen_opts),
            (1, 2),
        )
        self.assertEqual(
            eval_pure_policy_ast(self._expr("set([1, 2])"), options=frozen_opts),
            frozenset({1, 2}),
        )
        mp = eval_pure_policy_ast(
            self._expr("dict(a=[1, 2])"), options=frozen_opts)
        self.assertIsInstance(mp, MappingProxyType)
        self.assertEqual(mp["a"], (1, 2))

        # Python-invalid unhashable keys/elements MUST raise PolicyAstNodeError.
        invalid_exprs = (
            "{[1, 2]}",
            "{[1, 2]: 'v'}",
            "{{1}: 'v'}",
            "frozenset([[1, 2]])",
            "set([[1, 2]])",
            "dict([([1, 2], 'v')])",
            "{(1, [2]): 'v'}",
            "frozenset([(1, [2])])",
            "{tuple([[1]]): 'v'}",
        )
        for expr in invalid_exprs:
            with self.subTest(expr=expr):
                with self.assertRaisesRegex(PolicyAstNodeError, r"unhashable"):
                    eval_pure_policy_ast(self._expr(expr), options=frozen_opts)

    def test_options_depth_shadowing_records_and_referenced_names(self) -> None:
        # max_depth guard.
        with self.assertRaisesRegex(PolicyAstNodeError, r"max depth 2"):
            eval_pure_policy_ast(
                self._expr("(((1,),),)"),
                options=PolicyEvalOptions(max_depth=2),
            )

        # Bare vs qualified MappingProxyType shadowing stays distinct.
        bare_shadow = PolicyEvalOptions(
            shadowed_names=frozenset({"MappingProxyType"}))
        with self.assertRaisesRegex(
                PolicyAstNodeError, r"shadowed constructor 'MappingProxyType'"):
            eval_pure_policy_ast(
                self._expr("MappingProxyType({'a': 1})"), options=bare_shadow)
        qual_ok = eval_pure_policy_ast(
            self._expr("types.MappingProxyType({'a': 1})"), options=bare_shadow)
        self.assertEqual(qual_ok["a"], 1)

        mod_shadow = PolicyEvalOptions(shadowed_names=frozenset({"types"}))
        with self.assertRaisesRegex(
                PolicyAstNodeError, r"shadowed module 'types'"):
            eval_pure_policy_ast(
                self._expr("types.MappingProxyType({'a': 1})"),
                options=mod_shadow)
        bare_ok = eval_pure_policy_ast(
            self._expr("MappingProxyType({'a': 1})"), options=mod_shadow)
        self.assertEqual(bare_ok["a"], 1)

        # allowed_records with record_factory=None MUST reject before evaluating args.
        no_factory = PolicyEvalOptions(allowed_records=frozenset({"MyRec"}))
        with self.assertRaisesRegex(
                PolicyAstNodeError,
                r"Unsupported policy call 'MyRec' at line 1 \(allowed:.*tuple\)") as ctx:
            eval_pure_policy_ast(
                self._expr("MyRec(unknown_name)"), options=no_factory)
        self.assertNotIn("MyRec,", str(ctx.exception))

        # Allowed list reflects effective mutable ctors + record names.
        captured: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

        def _factory(name: str, args: tuple[object, ...],
                     kwargs: MappingProxyType[str, object] | dict[str, object]):
            captured.append((name, args, dict(kwargs)))
            return (name, args, dict(kwargs))

        rec_opts = PolicyEvalOptions(
            freeze_containers=True,
            allow_mutable_ctors=True,
            allowed_records=frozenset({"MyRec"}),
            record_factory=_factory,
        )
        built = eval_pure_policy_ast(
            self._expr("MyRec([1, 2], k={'x': [3]})"), options=rec_opts)
        self.assertEqual(built[0], "MyRec")
        self.assertEqual(built[1], ((1, 2),))
        self.assertIsInstance(built[2]["k"], MappingProxyType)
        self.assertEqual(built[2]["k"]["x"], (3,))
        with self.assertRaisesRegex(
                PolicyAstNodeError, r"allowed:.*MyRec.*dict.*list.*set"):
            eval_pure_policy_ast(self._expr("nope(1)"), options=rec_opts)

        # referenced_names collects every env lookup.
        refs: set[str] = set()
        val = eval_pure_policy_ast(
            self._expr("(A, {'b': B})"),
            env={"A": 1, "B": 2, "UNUSED": 3},
            referenced_names=refs,
        )
        self.assertEqual(val, (1, {"b": 2}))
        self.assertEqual(refs, {"A", "B"})

    def test_extract_literal_ratchet_spec_evicts_non_literal_helper(self) -> None:
        src = (
            "HELPER = frozenset({'old.py'})\n"
            "HELPER = dynamic_call()\n"
            "TARGET = HELPER\n"
        )
        with self.assertRaisesRegex(ValueError, r"Unknown policy symbol.*HELPER"):
            extract_literal_ratchet_spec(
                src, filename="evict.py", target_names=frozenset({"TARGET"}))

        ann_stmt = ast.parse("X: int = 1\n").body[0]
        name, val_node, ann_node = single_target_assignment(ann_stmt)
        self.assertEqual(name, "X")
        self.assertIsInstance(val_node, ast.Constant)
        self.assertIsInstance(ann_node, ast.Name)
        plain_stmt = ast.parse("Y = 2\n").body[0]
        self.assertEqual(single_target_assignment(plain_stmt)[2], None)
        self.assertEqual(
            single_target_assignment(ast.parse("a, b = 1, 2\n").body[0]),
            (None, None, None),
        )


if __name__ == "__main__":
    unittest.main()
