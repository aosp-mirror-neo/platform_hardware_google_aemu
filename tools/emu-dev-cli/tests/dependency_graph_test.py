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
"""Comprehensive tests for pure zero-I/O cross-language dependency graph."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, MutableMapping
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType
from typing import get_type_hints
import unittest

from core.architecture_validators import validate_pure_zero_io_module
from lib import dependency_graph as dg
from lib.dependency_graph import (
    COMPANION_HEADER_EXTENSIONS,
    DEP_CAP_EXCEEDED,
    DependencyDigestResult,
    DependencyGraphResult,
    EnclosingPackageRootIndex,
    ImportResolution,
    ImportSpecifierResolver,
    MAX_DEP_HOPS,
    MAX_PACKAGE_SIBLINGS,
    PACKAGE_ROOT_MARKERS,
    PYTHON_PACKAGE_SEARCH_ROOTS,
    PythonImportSpec,
    SameDirectoryPackageSiblings,
    SiblingLookupResult,
    TreeSnapshotView,
    TreeSnapshotViewProtocol,
    dependency_tree_digest,
    dependency_tree_digest_info,
    extract_cpp_includes,
    extract_go_imports,
    extract_jvm_imports,
    extract_python_imports,
    extract_ts_js_specifiers,
    is_test_filename,
    join_repo_path,
    normalize_repo_path,
    parent_dir,
    parse_go_mod_module,
    path_suffix,
    resolve_dependency_graph,
    stateful_dependency_paths,
    strip_clike_comments,
)


class _DuckSnapshotView:
    """Minimal duck-typed class satisfying `TreeSnapshotViewProtocol`."""

    def __init__(self, texts: Mapping[str, str], oids: Mapping[str,
                                                               str]) -> None:
        self._paths = tuple(sorted(texts.keys()))
        self._texts = dict(texts)
        self._oids = MappingProxyType(dict(oids))

    @property
    def paths(self) -> tuple[str, ...]:
        return self._paths

    @property
    def blob_oids(self) -> Mapping[str, str]:
        return self._oids

    def read_text_fn(self, path: str) -> str | None:
        return self._texts.get(path)


class PureZeroIoContractTest(unittest.TestCase):
    """Verifies every dependency-graph module passes zero-I/O AST audits."""

    def test_all_dependency_graph_modules_are_pure_zero_io(self) -> None:
        lib_dir = Path(dg.__file__).resolve().parent
        for fname in (
                "dependency_graph_parsers.py",
                "dependency_graph_index.py",
                "dependency_graph_resolver.py",
                "dependency_graph.py",
        ):
            src = (lib_dir / fname).read_text(encoding="utf-8")
            errs = validate_pure_zero_io_module(src, f"src/lib/{fname}")
            self.assertEqual(errs, [], f"{fname}: {errs}")
        self.assertTrue(dg.__PURE_ZERO_IO__)
        self.assertEqual(PYTHON_PACKAGE_SEARCH_ROOTS, ("src", ".", "workflows"))
        self.assertEqual(PACKAGE_ROOT_MARKERS,
                         ("BUILD.bazel", "BUILD", "pyproject.toml"))
        self.assertEqual(COMPANION_HEADER_EXTENSIONS,
                         (".h", ".hpp", ".hh", ".inc", ".inl"))
        self.assertEqual(MAX_DEP_HOPS, 3)
        self.assertEqual(MAX_PACKAGE_SIBLINGS, 64)


class ParsersAndPathHelpersTest(unittest.TestCase):
    """Covers path normalization, comment stripping, and 6 language parsers."""

    def test_path_helpers_and_rejections(self) -> None:
        self.assertEqual(normalize_repo_path("./a//b/./c.py"), "a/b/c.py")
        self.assertEqual(normalize_repo_path("a\\b\\sub\\..\\c.py"), "a/b/c.py")
        self.assertEqual(normalize_repo_path("/leading/slash/"),
                         "leading/slash")
        self.assertEqual(normalize_repo_path("."), "")
        with self.assertRaises(ValueError):
            normalize_repo_path("a/\x00b")
        with self.assertRaises(ValueError):
            normalize_repo_path("../escape.py")
        with self.assertRaises(ValueError):
            normalize_repo_path("a/../../escape.py")

        self.assertEqual(join_repo_path("a/b", "../c.h"), "a/c.h")
        self.assertEqual(join_repo_path("a/b", "./sub/c.h"), "a/b/sub/c.h")
        self.assertEqual(join_repo_path("", "x.h"), "x.h")
        self.assertIsNone(join_repo_path("a", "../../etc/passwd"))
        self.assertIsNone(join_repo_path("a", ""))
        self.assertIsNone(join_repo_path("a", "bad\x00.h"))

        self.assertEqual(parent_dir("top.py"), "")
        self.assertEqual(parent_dir("a/b/mod.py"), "a/b")
        self.assertEqual(path_suffix("a/FILE.HPP"), ".hpp")
        self.assertEqual(path_suffix("Makefile"), "")

    def test_is_test_filename_patterns(self) -> None:
        self.assertTrue(is_test_filename("pkg/foo_test.go"))
        self.assertFalse(is_test_filename("pkg/foo.go"))
        self.assertTrue(is_test_filename("pkg/FooTest.kt"))
        self.assertTrue(is_test_filename("pkg/FooTests.java"))
        self.assertTrue(is_test_filename("pkg/TestFoo.java"))
        self.assertTrue(is_test_filename("pkg/test_foo.kt"))
        self.assertTrue(is_test_filename("pkg/foo_test.java"))
        self.assertTrue(is_test_filename("pkg/foo_unittest.kt"))
        self.assertFalse(is_test_filename("pkg/Test.kt"))
        self.assertFalse(is_test_filename("pkg/Tester.kt"))
        self.assertFalse(is_test_filename("pkg/StateMachine.kt"))
        self.assertFalse(is_test_filename("pkg/foo_test.py"))

    def test_strip_clike_comments_edge_cases(self) -> None:
        # Keeps strings, triple-quoted Kotlin strings, nested block comments.
        kt = ('val a = """/* keep */ // keep"""\n'
              'val b = "hello // keep"\n'
              '/* outer /* inner */ still outer\nline2 */\n'
              'val c = 1 // trailing comment\n'
              'val d = """unterminated')
        cleaned = strip_clike_comments(kt,
                                       nested_block_comments=True,
                                       allow_triple_double=True,
                                       allow_backtick_strings=False)
        self.assertIn("/* keep */ // keep", cleaned)
        self.assertIn("hello // keep", cleaned)
        self.assertNotIn("still outer", cleaned)
        self.assertNotIn("trailing comment", cleaned)
        self.assertIn("unterminated", cleaned)

        # Backslash escape and newline break inside single/double quotes.
        esc = 'a = "hi\\"//not"\n// real\nb = `raw\\`\n// after`'
        out_ts = strip_clike_comments(esc,
                                      allow_backtick_strings=True,
                                      escape_in_backticks=True)
        self.assertIn("hi\\\"//not", out_ts)
        self.assertNotIn("real", out_ts)
        self.assertIn("// after", out_ts)

        # Go raw backticks do NOT escape closing backtick with backslash.
        go_raw = 'p := `C:\\dir\\` // drop comment\nimport "pkg/a"'
        out_go = strip_clike_comments(go_raw,
                                      allow_backtick_strings=True,
                                      escape_in_backticks=False)
        self.assertNotIn("drop comment", out_go)
        self.assertIn('import "pkg/a"', out_go)

        # C++17 digit separators must not start a fake char literal.
        cpp = "int n = 1'000; // comment\n#include \"real.h\"\n"
        out_cpp = strip_clike_comments(cpp,
                                       allow_backtick_strings=False,
                                       allow_digit_separator=True)
        self.assertNotIn("comment", out_cpp)
        self.assertIn('#include "real.h"', out_cpp)

    def test_extract_python_imports_ast_and_syntax_fallback(self) -> None:
        self.assertEqual(extract_python_imports(""), ())
        valid = ("from __future__ import annotations\n"
                 "import alpha.beta as ab\n"
                 "from core.errors import ExecutionError, UsageError\n"
                 "from . import sibling\n"
                 "from ..pkg import *\n"
                 "def inner():\n"
                 "    import late_mod\n")
        specs = extract_python_imports(valid)
        self.assertEqual(
            specs,
            (
                PythonImportSpec(0, "alpha.beta"),
                PythonImportSpec(0, "core.errors",
                                 ("ExecutionError", "UsageError")),
                PythonImportSpec(1, "", ("sibling",)),
                PythonImportSpec(2, "pkg", (), is_star=True),
                PythonImportSpec(0, "late_mod"),
            ),
        )
        # Verify frozen PythonImportSpec and syntax-error regex fallback.
        with self.assertRaises(FrozenInstanceError):
            specs[0].module = "mutated"  # type: ignore[misc]
        broken = ("from __future__ import annotations\n"
                  "from .helper import run_fn as r, init_fn\n"
                  "from ..star import *\n"
                  "import mod_a, mod_b as mb\n"
                  "def oops(:\n")
        fb = extract_python_imports(broken)
        self.assertIn(PythonImportSpec(1, "helper", ("run_fn", "init_fn")), fb)
        self.assertIn(PythonImportSpec(2, "star", (), is_star=True), fb)
        self.assertIn(PythonImportSpec(0, "mod_a"), fb)
        self.assertIn(PythonImportSpec(0, "mod_b"), fb)

    def test_extract_cpp_ts_jvm_go_and_gomod(self) -> None:
        self.assertEqual(extract_cpp_includes(""), ())
        cpp = ('// #include "commented.h"\n'
               '/* #include "blocked.h" */\n'
               '#include <vector>\n'
               '#  include "a/b.h"\n'
               '#include \\\n"cont.h"\n'
               '#include "a/b.h"\n')
        self.assertEqual(extract_cpp_includes(cpp), ("a/b.h", "cont.h"))

        self.assertEqual(extract_ts_js_specifiers(""), ())
        ts = ("// import { no } from './ignored';\n"
              "import { a, b } from './alpha';\n"
              "import type { T } from './types.js';\n"
              "export * from './barrel';\n"
              "export * as ns from '../ns';\n"
              "export {\n  x,\n  y as z\n} from './reexport';\n"
              "import './side_effect';\n"
              "const m = await import('./dynamic');\n"
              "const r = require('./cjs');\n")
        self.assertEqual(
            extract_ts_js_specifiers(ts),
            ("./alpha", "./types.js", "./barrel", "../ns", "./reexport",
             "./side_effect", "./dynamic", "./cjs"),
        )

        self.assertEqual(extract_jvm_imports("", is_kotlin=True), ())
        kt = ("/* outer /* import nope.Bad */ */\n"
              "import com.acme.Foo as MyFoo\n"
              "import com.acme.`when`.Bar\n"
              "import com.acme.pkg.*\n")
        self.assertEqual(
            extract_jvm_imports(kt, is_kotlin=True),
            ("com.acme.Foo", "com.acme.when.Bar", "com.acme.pkg.*"),
        )
        java = "import static com.acme.Util.CONST;\nimport com.acme.Svc;\n"
        self.assertEqual(
            extract_jvm_imports(java, is_kotlin=False),
            ("com.acme.Util.CONST", "com.acme.Svc"),
        )

        self.assertEqual(extract_go_imports(""), ())
        go = ('package main\n'
              'import "fmt"\n'
              'import alias "example.com/app/internal/state"\n'
              'import (\n'
              '  // "example.com/app/ignored"\n'
              '  _ "example.com/app/initpkg"\n'
              '  . `example.com/app/dotpkg`\n'
              '  \n'
              ')\n')
        self.assertEqual(
            extract_go_imports(go),
            ("fmt", "example.com/app/internal/state", "example.com/app/initpkg",
             "example.com/app/dotpkg"),
        )
        self.assertEqual(
            parse_go_mod_module('module example.com/my/repo\n\ngo 1.22\n'),
            "example.com/my/repo",
        )
        self.assertEqual(
            parse_go_mod_module('module example.com/my/repo // inline\n'),
            "example.com/my/repo",
        )
        self.assertIsNone(parse_go_mod_module("module   // empty\n"))
        self.assertIsNone(parse_go_mod_module("go 1.22\n"))


class IndexAndResolutionTest(unittest.TestCase):
    """Covers `EnclosingPackageRootIndex`, siblings, and all 6 resolvers."""

    def test_tree_snapshot_view_and_protocol_immutability(self) -> None:
        raw = {"./a.py": "x = 1\n", "café/🚀.py": "y = 'π'\n"}
        view = TreeSnapshotView.from_texts(raw)
        self.assertIsInstance(view, TreeSnapshotViewProtocol)
        self.assertEqual(view.paths, frozenset({"a.py", "café/🚀.py"}))
        self.assertEqual(view.read_text("./a.py"), "x = 1\n")
        self.assertEqual(view.read_text("café/🚀.py"), "y = 'π'\n")
        self.assertIsNone(view.read_text("missing.py"))
        with self.assertRaises(TypeError):
            view.blob_oids["a.py"] = "bad"  # type: ignore[index]
        # Explicit blob OIDs and default _read_none path.
        v_oid = TreeSnapshotView.from_texts({"a.py": "hi"},
                                            blob_oids={"a.py": "AABB"})
        self.assertEqual(v_oid.blob_oids["a.py"], "aabb")
        v_empty = TreeSnapshotView(paths=frozenset({"only.py"}))
        self.assertIsNone(v_empty.read_text("only.py"))

    def test_enclosing_package_root_index_markers_and_ancestors(self) -> None:
        paths = (
            "README.md",
            "",
            "tools/emu-dev-cli/BUILD.bazel",
            "tools/emu-dev-cli/perf_probe/BUILD",
            "tools/emu-dev-cli/src/lib/foo.py",
            "pypkg/pyproject.toml",
            "pypkg/src/mod.py",
            "loose/bar.py",
        )
        idx = EnclosingPackageRootIndex.from_paths(paths)
        self.assertEqual(idx.resolve("tools/emu-dev-cli/src/lib/foo.py"),
                         "tools/emu-dev-cli")
        self.assertEqual(idx.resolve("tools/emu-dev-cli/perf_probe/apk.py"),
                         "tools/emu-dev-cli/perf_probe")
        self.assertEqual(
            idx.ancestor_roots("tools/emu-dev-cli/perf_probe/apk.py"),
            ("tools/emu-dev-cli/perf_probe", "tools/emu-dev-cli", ""),
        )
        self.assertEqual(idx.resolve("pypkg/src/mod.py"), "pypkg")
        self.assertEqual(idx.resolve("loose/bar.py"), "")
        self.assertEqual(idx.ancestor_roots("README.md"), ("",))
        idx_root = EnclosingPackageRootIndex.from_paths(("BUILD.bazel", "a.py"))
        self.assertEqual(idx_root.ancestor_roots("a.py"), ("",))

    def test_python_nested_build_bazel_import_priority_order(self) -> None:
        # Exact `BUILD.bazel` `imports = ["src", ".", "workflows"]` priority:
        # pkg_dir/src -> pkg_dir/. -> pkg_dir/workflows -> root src -> . -> wf.
        base_files = {
            "tools/emu-dev-cli/BUILD.bazel": "",
            "tools/emu-dev-cli/src/lib/entry.py":
                ("import shared\n"
                 "import root_only\n"
                 "from . import local_sib\n"
                 "from ..core import errors\n"
                 "from pkg import sub\n"
                 "from ......escape import nope\n"),
            "tools/emu-dev-cli/src/lib/__init__.py": "",
            "tools/emu-dev-cli/src/lib/local_sib.py": "",
            "tools/emu-dev-cli/src/core/__init__.py": "",
            "tools/emu-dev-cli/src/core/errors.py": "",
            "tools/emu-dev-cli/src/pkg/__init__.py": "",
            "tools/emu-dev-cli/src/pkg/sub.py": "",
            "tools/emu-dev-cli/src/shared.py": "v = 'pkg_src'",
            "tools/emu-dev-cli/shared.py": "v = 'pkg_dot'",
            "tools/emu-dev-cli/workflows/shared.py": "v = 'pkg_wf'",
            "src/shared.py": "v = 'repo_src'",
            "src/root_only.py": "v = 'repo_src'",
            "root_only.py": "v = 'repo_dot'",
            "workflows/root_only.py": "v = 'repo_wf'",
        }
        view = TreeSnapshotView.from_texts(base_files)
        deps = stateful_dependency_paths(view,
                                         ["tools/emu-dev-cli/src/lib/entry.py"],
                                         max_hops=1)
        self.assertIn("tools/emu-dev-cli/src/shared.py", deps)
        self.assertNotIn("tools/emu-dev-cli/shared.py", deps)
        self.assertNotIn("tools/emu-dev-cli/workflows/shared.py", deps)
        self.assertNotIn("src/shared.py", deps)
        self.assertIn("src/root_only.py", deps)
        self.assertNotIn("root_only.py", deps)
        self.assertIn("tools/emu-dev-cli/src/lib/local_sib.py", deps)
        self.assertIn("tools/emu-dev-cli/src/lib/__init__.py", deps)
        self.assertIn("tools/emu-dev-cli/src/core/errors.py", deps)
        self.assertIn("tools/emu-dev-cli/src/pkg/__init__.py", deps)
        self.assertIn("tools/emu-dev-cli/src/pkg/sub.py", deps)

        # Drop pkg_dir/src/shared.py -> pkg_dir/shared.py (`.`) wins.
        f2 = dict(base_files)
        del f2["tools/emu-dev-cli/src/shared.py"]
        r2 = ImportSpecifierResolver(TreeSnapshotView.from_texts(f2))
        self.assertEqual(
            r2.resolve_python_import("tools/emu-dev-cli/src/lib/entry.py",
                                     PythonImportSpec(0, "shared")),
            ("tools/emu-dev-cli/shared.py",),
        )
        # Drop pkg_dir/shared.py -> pkg_dir/workflows/shared.py wins.
        del f2["tools/emu-dev-cli/shared.py"]
        r3 = ImportSpecifierResolver(TreeSnapshotView.from_texts(f2))
        self.assertEqual(
            r3.resolve_python_import("tools/emu-dev-cli/src/lib/entry.py",
                                     PythonImportSpec(0, "shared")),
            ("tools/emu-dev-cli/workflows/shared.py",),
        )
        # Drop pkg_dir/workflows/shared.py -> repo-root src/shared.py wins.
        del f2["tools/emu-dev-cli/workflows/shared.py"]
        r4 = ImportSpecifierResolver(TreeSnapshotView.from_texts(f2))
        self.assertEqual(
            r4.resolve_python_import("tools/emu-dev-cli/src/lib/entry.py",
                                     PythonImportSpec(0, "shared")),
            ("src/shared.py",),
        )
        # `.pyi` fallback & empty module resolution.
        r_pyi = ImportSpecifierResolver(
            TreeSnapshotView.from_texts({"stub.pyi": "def f(): ...\n"}))
        self.assertEqual(
            r_pyi.resolve_python_import("caller.py",
                                        PythonImportSpec(0, "stub")),
            ("stub.pyi",),
        )
        self.assertEqual(
            r_pyi.resolve_python_import("caller.py", PythonImportSpec(0, "")),
            (),
        )

    def test_cpp_companions_includes_and_3_hop_chain(self) -> None:
        files = {
            "emu/BUILD.bazel":
                "",
            "emu/src/foo.cc":
                '#include "goldfish/state.h"\n',
            "emu/src/foo.hh":
                '#include "state_types.inl"\n',
            "emu/src/state_types.inl":
                '#include "deep_hop3.inc"\n',
            "emu/src/deep_hop3.inc":
                '#include "beyond_hop4.h"\n',
            "emu/src/beyond_hop4.h":
                "// should stop before hop 4\n",
            "emu/libs/base/include/goldfish/state.h":
                '#include "emu_inc.hpp"\n',
            "emu/include/emu_inc.hpp":
                "// via pkg_dir/include\n",
            "other/include/global_hdr.h":
                "// repo wide suffix match\n",
            "emu/src/pkg_rel.cc":
                '#include "global_hdr.h"\n',
            "emu/direct.h":
                "// pkg_dir rooted\n",
            "emu/src/direct_user.cc":
                '#include "direct.h"\n',
        }
        view = TreeSnapshotView.from_texts(files)
        res = resolve_dependency_graph(view, ["emu/src/foo.cc"])
        self.assertEqual(
            set(res.dependency_paths),
            {
                "emu/src/foo.hh",  # hop 1 companion
                "emu/libs/base/include/goldfish/state.h",  # hop 1 include
                "emu/src/state_types.inl",  # hop 2
                "emu/include/emu_inc.hpp",  # hop 2
                "emu/src/deep_hop3.inc",  # hop 3
            },
        )
        self.assertNotIn("emu/src/beyond_hop4.h", res.dependency_paths)
        self.assertEqual(res.hop_depths["emu/src/foo.hh"], 1)
        self.assertEqual(res.hop_depths["emu/src/state_types.inl"], 2)
        self.assertEqual(res.hop_depths["emu/src/deep_hop3.inc"], 3)

        resolver = ImportSpecifierResolver(view)
        self.assertEqual(resolver.resolve_cpp_companions("emu/src/foo.hh"), ())
        self.assertEqual(resolver.resolve_cpp_include("emu/src/foo.cc", ""), ())
        self.assertEqual(
            resolver.resolve_cpp_include("emu/src/pkg_rel.cc", "global_hdr.h"),
            ("other/include/global_hdr.h",),
        )
        self.assertEqual(
            resolver.resolve_cpp_include("emu/src/direct_user.cc", "direct.h"),
            ("emu/direct.h",),
        )
        self.assertEqual(
            resolver.resolve_cpp_include("emu/src/foo.cc", "missing.h"), ())

    def test_ts_js_barrel_reexports_and_extension_remapping(self) -> None:
        files = {
            "ui/Parser.ts": ("import { x } from './barrel';\n"
                             "import { View } from './widget.js';\n"
                             "import { comp } from './view.jsx';\n"
                             "import { ext } from 'react';\n"
                             "import { esc } from '../../../../escape';\n"
                             "import { mod } from './sub/';\n"
                             "import { exact } from './data.ts';\n"),
            "ui/barrel/index.ts":
                "export * from './Base128Stream.js';\n",
            "ui/barrel/Base128Stream.ts":
                "export { Wire } from './wire_defs';\n",
            "ui/barrel/wire_defs.d.ts":
                "export interface Wire {}\n",
            "ui/widget.tsx":
                "export const View = 1;\n",
            "ui/view.tsx":
                "export const comp = 2;\n",
            "ui/sub/index.tsx":
                "export const mod = 3;\n",
            "ui/data.ts":
                "export const exact = 4;\n",
        }
        view = TreeSnapshotView.from_texts(files)
        res = resolve_dependency_graph(view, ["ui/Parser.ts"])
        self.assertEqual(
            set(res.dependency_paths),
            {
                "ui/barrel/index.ts",  # hop 1
                "ui/widget.tsx",  # hop 1 (.js -> .tsx remap)
                "ui/view.tsx",  # hop 1 (.jsx -> .tsx remap)
                "ui/sub/index.tsx",  # hop 1 (trailing slash dir index)
                "ui/data.ts",  # hop 1 (exact match)
                "ui/barrel/Base128Stream.ts",  # hop 2 barrel re-export
                "ui/barrel/wire_defs.d.ts",  # hop 3 .d.ts resolution
            },
        )
        resolver = ImportSpecifierResolver(view)
        self.assertEqual(
            resolver.resolve_ts_js_specifier("ui/Parser.ts", "./missing"), ())

    def test_kotlin_java_explicit_imports_and_siblings(self) -> None:
        files = {
            "pkg/BUILD.bazel":
                "",
            "pkg/src/com/acme/svc/Main.kt":
                ("import com.acme.model.StateEnum as St\n"
                 "import com.acme.model.Outer.Inner\n"
                 "import com.acme.wild.*\n"
                 "import java.util.List\n"),
            "pkg/src/com/acme/svc/SiblingHelper.kt":
                "class SiblingHelper\n",
            "pkg/src/com/acme/svc/JavaSibling.java":
                "class JavaSibling {}\n",
            "pkg/src/com/acme/svc/MainTest.kt":
                "// ignored test file\n",
            "pkg/src/com/acme/svc/TestMain.java":
                "// ignored test file\n",
            "pkg/src/com/acme/model/StateEnum.kt":
                "enum class StateEnum\n",
            "pkg/src/com/acme/model/Outer.java":
                "class Outer { class Inner {} }\n",
            "pkg/src/com/acme/model/NotSeedSibling.kt":
                "// hop-2 sibling stays excluded\n",
            "pkg/src/com/acme/wild/Alpha.kt":
                "class Alpha\n",
            "pkg/src/com/acme/wild/AlphaTest.kt":
                "// ignored\n",
        }
        view = TreeSnapshotView.from_texts(files)
        deps = stateful_dependency_paths(view, ["pkg/src/com/acme/svc/Main.kt"])
        self.assertEqual(
            deps,
            frozenset({
                "pkg/src/com/acme/svc/SiblingHelper.kt",
                "pkg/src/com/acme/svc/JavaSibling.java",
                "pkg/src/com/acme/model/StateEnum.kt",
                "pkg/src/com/acme/model/Outer.java",
                "pkg/src/com/acme/wild/Alpha.kt",
            }),
        )
        # Edge case empty/wildcard resolver lookups.
        r = ImportSpecifierResolver(view)
        self.assertEqual(r.resolve_jvm_import("a.kt", "").targets, ())
        self.assertEqual(r.resolve_jvm_import("a.kt", ".*").targets, ())

    def test_go_imports_gomod_and_same_dir_siblings(self) -> None:
        files = {
            "svc/go.mod": "module example.com/acme/svc\n\ngo 1.22\n",
            "svc/cmd/main.go": ('package cmd\n'
                                'import (\n'
                                '  "fmt"\n'
                                '  "example.com/acme/svc/internal/state"\n'
                                '  "github.com/org/fallback/util"\n'
                                '  "github.com/pkg/errors"\n'
                                '  "github.com/other/multi/subpkg"\n'
                                ')\n'),
            "svc/cmd/helper.go": "package cmd\n",
            "svc/cmd/main_test.go": "package cmd\n",
            "svc/internal/state/machine.go": "package state\n",
            "svc/internal/state/machine_test.go": "package state\n",
            "vendor/github.com/org/fallback/util/u.go": "package util\n",
            "internal/errors/err.go": "package errors\n",
            "local/multi/subpkg/m.go": "package subpkg\n",
            "direct/d.go": "package direct\n",
            "caller.go": 'package root\nimport "direct"\n',
        }
        view = TreeSnapshotView.from_texts(files)
        deps = stateful_dependency_paths(view, ["svc/cmd/main.go"])
        # Note: external "github.com/pkg/errors" must NOT match unrelated
        # single-leaf directory "internal/errors/err.go".
        self.assertEqual(
            deps,
            frozenset({
                "svc/cmd/helper.go",
                "svc/internal/state/machine.go",
                "vendor/github.com/org/fallback/util/u.go",
                "local/multi/subpkg/m.go",
            }),
        )
        self.assertNotIn("internal/errors/err.go", deps)
        self.assertEqual(
            stateful_dependency_paths(view, ["caller.go"]),
            frozenset({"direct/d.go"}),
        )
        r = ImportSpecifierResolver(view)
        self.assertEqual(r.resolve_go_import("caller.go", "").targets, ())

    def test_same_directory_siblings_cap_and_fail_closed_marker(self) -> None:
        # Exactly MAX_PACKAGE_SIBLINGS (64) other siblings -> NOT exceeded.
        files_64 = {
            f"pkg/S{i:03d}.kt": f"class S{i:03d}\n"
            for i in range(MAX_PACKAGE_SIBLINGS + 1)
        }
        files_64["pkg/S000Test.kt"] = "// excluded from sibling cap\n"
        view_64 = TreeSnapshotView.from_texts(files_64)
        res_64 = resolve_dependency_graph(view_64, ["pkg/S000.kt"])
        self.assertFalse(res_64.dep_cap_exceeded)
        self.assertEqual(len(res_64.dependency_paths), MAX_PACKAGE_SIBLINGS)
        self.assertNotIn(DEP_CAP_EXCEEDED, res_64.paths_with_markers)

        # Adding sibling #65 -> triggers fail-closed DEP_CAP_EXCEEDED!
        files_65 = dict(files_64)
        files_65["pkg/S065.kt"] = "class S065 // v1\n"
        view_65_v1 = TreeSnapshotView.from_texts(files_65)
        res_65 = resolve_dependency_graph(view_65_v1, ["pkg/S000.kt"])
        self.assertTrue(res_65.dep_cap_exceeded)
        self.assertEqual(res_65.capped_directories, ("pkg",))
        self.assertEqual(len(res_65.dependency_paths), MAX_PACKAGE_SIBLINGS)
        deps_marked = stateful_dependency_paths(view_65_v1, ["pkg/S000.kt"])
        self.assertIn(DEP_CAP_EXCEEDED, deps_marked)
        deps_raw = stateful_dependency_paths(view_65_v1, ["pkg/S000.kt"],
                                             include_cap_marker=False)
        self.assertNotIn(DEP_CAP_EXCEEDED, deps_raw)

        # Digest distinguishes uncapped vs capped, AND changes when the 65th
        # sibling beyond the cap changes!
        d_64 = dependency_tree_digest(view_64, ["pkg/S000.kt"])
        info_65_v1 = dependency_tree_digest_info(view_65_v1, ["pkg/S000.kt"])
        self.assertTrue(info_65_v1.dep_cap_exceeded)
        self.assertTrue(
            info_65_v1.tagged_digest.startswith(f"{DEP_CAP_EXCEEDED}:"))
        self.assertNotEqual(d_64, info_65_v1.digest)
        self.assertEqual(len(d_64), 64)

        files_65_v2 = dict(files_65)
        files_65_v2["pkg/S065.kt"] = "class S065 // MUTATED!\n"
        d_65_v2 = dependency_tree_digest(
            TreeSnapshotView.from_texts(files_65_v2), ["pkg/S000.kt"])
        self.assertNotEqual(info_65_v1.digest, d_65_v2)

        # Uncapped tagged_digest returns raw hex digest.
        info_64 = dependency_tree_digest_info(view_64, ["pkg/S000.kt"])
        self.assertEqual(info_64.tagged_digest, info_64.digest)

        # Go / JVM wildcard cap trigger using custom small limit.
        sibs = SameDirectoryPackageSiblings.from_paths((
            "",
            "g/a.go",
            "g/b.go",
            "g/c.go",
            "g/a_test.go",
            "notes.txt",
        ))
        self.assertEqual(sibs.siblings_for("notes.txt").siblings, ())
        go_capped = sibs.siblings_for("g/a.go", max_package_siblings=1)
        self.assertTrue(go_capped.cap_exceeded)
        self.assertEqual(go_capped.siblings, ("g/b.go",))
        self.assertEqual(go_capped.total_siblings, 2)
        with self.assertRaises(ValueError):
            sibs.siblings_for("g/a.go", max_package_siblings=-1)

        # Also test wildcard JVM cap & Go import cap propagation.
        wc_files = {
            "a/Use.kt": "import com.big.*\n",
            "com/big/A.kt": "",
            "com/big/B.kt": "",
            "com/big/C.kt": "",
        }
        wc_res = resolve_dependency_graph(TreeSnapshotView.from_texts(wc_files),
                                          ["a/Use.kt"],
                                          max_package_siblings=2)
        self.assertTrue(wc_res.dep_cap_exceeded)
        self.assertEqual(wc_res.capped_directories, ("com/big",))

        go_wc = {
            "use/main.go": 'package u\nimport "big"\n',
            "big/a.go": "package big\n",
            "big/b.go": "package big\n",
            "big/c.go": "package big\n",
        }
        go_res = resolve_dependency_graph(TreeSnapshotView.from_texts(go_wc),
                                          ["use/main.go"],
                                          max_package_siblings=2)
        self.assertTrue(go_res.dep_cap_exceeded)
        self.assertEqual(go_res.capped_directories, ("big",))

        no_oid_view = TreeSnapshotView(
            paths=frozenset(go_wc.keys()),
            blob_oids={},
            read_text_fn=go_wc.get,
        )
        go_wc_v2 = dict(go_wc)
        go_wc_v2["big/c.go"] = "package big // MUTATED\n"
        no_oid_v2 = TreeSnapshotView(
            paths=frozenset(go_wc_v2.keys()),
            blob_oids={},
            read_text_fn=go_wc_v2.get,
        )
        d_no_oid_1 = dependency_tree_digest(no_oid_view, ["use/main.go"],
                                            max_package_siblings=2)
        d_no_oid_2 = dependency_tree_digest(no_oid_v2, ["use/main.go"],
                                            max_package_siblings=2)
        self.assertEqual(len(d_no_oid_1), 64)
        self.assertNotEqual(d_no_oid_1, d_no_oid_2)


class GraphTraversalAndDigestTest(unittest.TestCase):
    """Covers cycles, diamonds, Unicode, unreadable blobs, and validations."""

    def test_cycle_safety_and_overlapping_seeds(self) -> None:
        files = {
            "a.py": "import b\n",
            "b.py": "import c\nimport a\n",
            "c.py": "import a\nimport d\n",
            "d.py": "import e\n",
            "e.py": "x = 1\n",
        }
        read_counts: dict[str, int] = {}

        def _counting_read(path: str) -> str | None:
            read_counts[path] = read_counts.get(path, 0) + 1
            return files.get(path)

        view = TreeSnapshotView(
            paths=frozenset(files.keys()),
            blob_oids={
                p: f"{i:040x}" for i, p in enumerate(sorted(files))
            },
            read_text_fn=_counting_read,
        )
        res = resolve_dependency_graph(view, ["a.py", "a.py", ""])
        self.assertEqual(res.dependency_paths, ("b.py", "c.py", "d.py"))
        self.assertNotIn("a.py", res.dependency_paths)
        self.assertEqual(res.all_paths, ("a.py", "b.py", "c.py", "d.py"))
        # d.py is at hop 3 == MAX_DEP_HOPS, so it is NOT opened to read e.py!
        self.assertEqual(read_counts, {"a.py": 1, "b.py": 1, "c.py": 1})

        # Overlapping seeds exclude both seeds from `dependency_paths`.
        ov = resolve_dependency_graph(view, ["a.py", "b.py"], max_hops=1)
        self.assertEqual(ov.dependency_paths, ("c.py",))

    def test_unicode_paths_and_fallback_digest_without_blob_oids(self) -> None:
        duck_v1 = _DuckSnapshotView(
            {
                "café/main.py": "from . import helper\n",
                "café/helper.py": "VAL = '🚀_v1'\n",
            },
            oids={},
        )
        duck_v2 = _DuckSnapshotView(
            {
                "café/main.py": "from . import helper\n",
                "café/helper.py": "VAL = '🚀_v2'\n",
            },
            oids={},
        )
        d1 = dependency_tree_digest(duck_v1, ["café/main.py"])
        d1_again = dependency_tree_digest(duck_v1, ["café/main.py"])
        d2 = dependency_tree_digest(duck_v2, ["café/main.py"])
        self.assertEqual(d1, d1_again)
        self.assertNotEqual(d1, d2)

    def test_unreadable_file_missing_seed_zero_hops_and_errors(self) -> None:
        view = TreeSnapshotView(
            paths=frozenset({"src/a.py", "src/b.py"}),
            blob_oids={},
            read_text_fn=lambda p: "import b\n" if p == "src/a.py" else None,
        )
        res = resolve_dependency_graph(view, ["src/a.py"])
        self.assertEqual(res.dependency_paths, ("src/b.py",))
        self.assertEqual(res.unreadable_paths, ("src/b.py",))
        # Digest handles missing blob OID and unreadable `read_text_fn` -> None.
        digest = dependency_tree_digest(view, ["src/a.py"])
        self.assertEqual(len(digest), 64)

        # max_hops=0 and empty seed_paths fast paths.
        z = resolve_dependency_graph(view, ["src/a.py"], max_hops=0)
        self.assertEqual(z.dependency_paths, ())
        self.assertEqual(z.all_paths, ("src/a.py",))
        empty = resolve_dependency_graph(view, [])
        self.assertEqual(empty.seed_paths, ())
        self.assertEqual(empty.dependency_paths, ())

        # Validation guards.
        with self.assertRaises(ValueError):
            resolve_dependency_graph(view, ["src/a.py"], max_hops=-1)
        with self.assertRaises(ValueError):
            resolve_dependency_graph(view, ["src/a.py"],
                                     max_package_siblings=-1)

        # Verify deep-frozen result collections.
        self.assertIsInstance(res, DependencyGraphResult)
        with self.assertRaises(TypeError):
            res.hop_depths["x"] = 9  # type: ignore[index]
        imp_res = ImportResolution(targets=("a",))
        self.assertEqual(imp_res.targets, ("a",))
        sib_res = SiblingLookupResult("d", ("d/a.kt",), 1, False, ("d/a.kt",))
        self.assertEqual(sib_res.directory, "d")
        dr = DependencyDigestResult("0" * 64, False, res)
        self.assertEqual(dr.tagged_digest, "0" * 64)


class QaReviewRegressionTest(unittest.TestCase):
    """Targeted regression tests for edge cases in parsing, caps, and digests."""

    def test_capped_entries_union_merge_order_independent_and_mixed_lang(
            self) -> None:
        files = {
            "pkg/S00.kt": "import pkg.*\nclass S00\n",
            "pkg/S01.kt": "class S01\n",
            "pkg/S02.kt": "class S02\n",
            "pkg/S03.kt": "class S03\n",
            "pkg/g0.go": "package pkg\n",
            "pkg/g1.go": "package pkg\n",
            "pkg/g2.go": "package pkg\n",
            "pkg/g3.go": "package pkg\n",
        }
        view = TreeSnapshotView.from_texts(files)
        r_a = resolve_dependency_graph(view, ["pkg/S00.kt", "pkg/g0.go"],
                                       max_package_siblings=2)
        r_b = resolve_dependency_graph(view, ["pkg/g0.go", "pkg/S00.kt"],
                                       max_package_siblings=2)
        self.assertTrue(r_a.dep_cap_exceeded)
        expected_union = tuple(
            sorted(p for p in files
                   if p != "pkg/g0.go" or p in r_a.capped_sibling_paths["pkg"]))
        self.assertEqual(
            set(r_a.capped_sibling_paths["pkg"]),
            {
                "pkg/S00.kt",
                "pkg/S01.kt",
                "pkg/S02.kt",
                "pkg/S03.kt",
                "pkg/g1.go",
                "pkg/g2.go",
                "pkg/g3.go",
            },
        )
        self.assertEqual(r_a.capped_sibling_paths["pkg"],
                         r_b.capped_sibling_paths["pkg"])
        self.assertGreater(len(expected_union), 0)

        # Two JVM seeds in same capped directory keep both seeds' siblings.
        r_multi = resolve_dependency_graph(view, ["pkg/S00.kt", "pkg/S01.kt"],
                                           max_package_siblings=2)
        self.assertIn("pkg/S01.kt", r_multi.capped_sibling_paths["pkg"])
        self.assertIn("pkg/S00.kt", r_multi.capped_sibling_paths["pkg"])
        self.assertIn("pkg/S03.kt", r_multi.capped_sibling_paths["pkg"])

        # Mutating an overflow `.kt` file changes mixed-lang digest even when
        # `.go` seed was also scanned in the same directory.
        files_mut = dict(files)
        files_mut["pkg/S03.kt"] = "class S03 // changed\n"
        d1 = dependency_tree_digest(view, ["pkg/S00.kt", "pkg/g0.go"],
                                    max_package_siblings=2)
        d2 = dependency_tree_digest(TreeSnapshotView.from_texts(files_mut),
                                    ["pkg/S00.kt", "pkg/g0.go"],
                                    max_package_siblings=2)
        self.assertNotEqual(d1, d2)

    def test_jvm_static_enum_wildcard_and_kotlin_top_level_imports(
            self) -> None:
        files = {
            "app/src/com/acme/Main.kt": ("package com.acme\n"
                                         "import com.acme.model.StateEnum.*\n"
                                         "import com.acme.util.helperFn\n"),
            "app/src/com/acme/JavaCaller.java":
                ("package com.acme;\n"
                 "import static com.acme.model.StateEnum.*;\n"),
            "app/src/com/acme/model/StateEnum.kt":
                "enum class StateEnum { A }\n",
            "app/src/com/acme/util/Helpers.kt":
                "fun helperFn() = 1\n",
        }
        view = TreeSnapshotView.from_texts(files)
        kt_deps = stateful_dependency_paths(view, ["app/src/com/acme/Main.kt"],
                                            max_hops=1)
        self.assertIn("app/src/com/acme/model/StateEnum.kt", kt_deps)
        self.assertIn("app/src/com/acme/util/Helpers.kt", kt_deps)
        java_deps = stateful_dependency_paths(
            view, ["app/src/com/acme/JavaCaller.java"], max_hops=1)
        self.assertIn("app/src/com/acme/model/StateEnum.kt", java_deps)

    def test_jvm_explicit_import_of_test_named_production_file(self) -> None:
        files = {
            "app/Main.kt": ("import com.acme.TestConfig\n"
                            "import com.acme.SelfTest\n"),
            "app/com/acme/TestConfig.kt": "object TestConfig\n",
            "app/com/acme/SelfTest.java": "class SelfTest {}\n",
            "app/com/acme/Sibling.kt": "class Sibling\n",
        }
        view = TreeSnapshotView.from_texts(files)
        deps = stateful_dependency_paths(view, ["app/Main.kt"], max_hops=1)
        self.assertEqual(
            deps,
            frozenset({
                "app/com/acme/TestConfig.kt",
                "app/com/acme/SelfTest.java",
            }),
        )
        # Same-directory implicit sibling lookup STILL excludes test-named files.
        sib_deps = stateful_dependency_paths(view, ["app/com/acme/Sibling.kt"],
                                             max_hops=1)
        self.assertEqual(sib_deps, frozenset())

    def test_ts_js_regex_literals_empty_block_comment_and_unspaced_esm(
            self) -> None:
        src = ("const re = /[/*]/g;\n"
               "const bt = /`/;\n"
               "const ratio = a / b;\n"
               "export * from './after_regex';\n"
               "export{x,y}from'./unspaced_export';\n"
               "import{z}from'./unspaced_import';\n"
               "import type T from'./type_dep';\n")
        specs = extract_ts_js_specifiers(src)
        self.assertEqual(
            specs,
            ("./after_regex", "./unspaced_export", "./unspaced_import",
             "./type_dep"),
        )
        # Empty block comment emits separator space instead of pasting tokens.
        stripped = strip_clike_comments("import/**/com.acme.Foo;")
        self.assertEqual(stripped, "import com.acme.Foo;")
        self.assertEqual(
            extract_jvm_imports("import/**/com.acme.Foo;", is_kotlin=False),
            ("com.acme.Foo",))

    def test_ts_js_parent_directory_specifier_prefers_index(self) -> None:
        view = TreeSnapshotView.from_texts({
            "ui/sub/deep/Parser.ts": "import '../..';\n",
            "ui.ts": "export const wrong = 1;\n",
            "ui/index.ts": "export const right = 2;\n",
        })
        r = ImportSpecifierResolver(view)
        self.assertEqual(
            r.resolve_ts_js_specifier("ui/sub/deep/Parser.ts", "../.."),
            ("ui/index.ts",),
        )
        self.assertEqual(
            r.resolve_ts_js_specifier("ui/sub/Parser.ts", "./."),
            (),
        )

    def test_multi_seed_cross_imported_seed_invalidates_digest(self) -> None:
        v1 = TreeSnapshotView.from_texts({
            "a.py": "import b\n",
            "b.py": "STATE = 1\n",
        })
        v2 = TreeSnapshotView.from_texts({
            "a.py": "import b\n",
            "b.py": "STATE = 2\n",
        })
        g = resolve_dependency_graph(v1, ["a.py", "b.py"])
        self.assertEqual(g.cross_imported_seeds, ("b.py",))
        self.assertNotEqual(
            dependency_tree_digest(v1, ["a.py", "b.py"]),
            dependency_tree_digest(v2, ["a.py", "b.py"]),
        )
        # Independent seed edit (`c.py` not imported by `a.py`) keeps cross list empty.
        g_single = resolve_dependency_graph(v1, ["a.py"])
        self.assertEqual(g_single.cross_imported_seeds, ())

    def test_lazy_readonly_blob_oid_mapping_is_not_iterated_eagerly(
            self) -> None:

        class _CountingReadOnlyMap(Mapping[str, str]):

            def __init__(self, data: Mapping[str, str]) -> None:
                self._data = dict(data)
                self.iter_calls = 0
                self.getitem_keys: list[str] = []

            def __getitem__(self, key: str) -> str:
                self.getitem_keys.append(key)
                return self._data[key]

            def __iter__(self) -> Iterator[str]:
                self.iter_calls += 1
                return iter(self._data)

            def __len__(self) -> int:
                return len(self._data)

        oids = _CountingReadOnlyMap({
            "a.py": "1" * 40,
            "b.py": "2" * 40,
            "unused.py": "3" * 40,
        })
        texts = {
            "a.py": "import b\n",
            "b.py": "X = 1\n",
            "unused.py": "Y = 2\n"
        }
        view = TreeSnapshotView(paths=frozenset(texts),
                                blob_oids=oids,
                                read_text_fn=texts.get)
        self.assertEqual(oids.iter_calls, 0)
        self.assertEqual(oids.getitem_keys, [])
        self.assertEqual(stateful_dependency_paths(view, ["a.py"]),
                         frozenset({"b.py"}))
        self.assertEqual(oids.iter_calls, 0)
        self.assertEqual(oids.getitem_keys, [])
        _ = dependency_tree_digest(view, ["a.py"])
        self.assertEqual(oids.iter_calls, 0)
        self.assertEqual(oids.getitem_keys, ["b.py"])

        class _MutableMap(MutableMapping[str, str]):

            def __init__(self, data: Mapping[str, str]) -> None:
                self._d = dict(data)

            def __getitem__(self, k: str) -> str:
                return self._d[k]

            def __setitem__(self, k: str, v: str) -> None:
                self._d[k] = v

            def __delitem__(self, k: str) -> None:
                del self._d[k]

            def __iter__(self) -> Iterator[str]:
                return iter(self._d)

            def __len__(self) -> int:
                return len(self._d)

        with self.assertRaises(TypeError):
            TreeSnapshotView(paths=frozenset({"a.py"}),
                             blob_oids=_MutableMap({"a.py": "1" * 40}))

    def test_digest_nul_framing_prevents_tab_newline_aliasing(self) -> None:
        # Distinct graphs whose embedded \t/\n would collide under \t/\n framing.
        v1 = TreeSnapshotView(
            paths=frozenset({"s.py", "a\tb.py"}),
            blob_oids={
                "s.py": "1" * 40,
                "a\tb.py": "2" * 40
            },
            read_text_fn=lambda p: "" if p else None,
        )
        v2 = TreeSnapshotView(
            paths=frozenset({"s.py", "a.py", "b.py"}),
            blob_oids={
                "s.py": "1" * 40,
                "a.py": "2" * 40,
                "b.py": "3" * 40
            },
            read_text_fn=lambda p: "" if p else None,
        )
        self.assertNotEqual(
            dependency_tree_digest(v1, ["a\tb.py"]),
            dependency_tree_digest(v2, ["a.py", "b.py"]),
        )

    def test_get_type_hints_resolves_hash_entry_identity(self) -> None:
        hints = get_type_hints(dg._hash_entry_identity)
        self.assertIn("hasher", hints)

    def test_bot_review_regressions(self) -> None:
        from lib.dependency_graph_parsers import (
            extract_cpp_includes,
            extract_jvm_imports,
            extract_python_imports,
            extract_ts_js_specifiers,
            normalize_repo_path,
        )
        # Error messages echo offending values & constraints.
        view = TreeSnapshotView.from_texts({"a.py": ""})
        with self.assertRaisesRegex(ValueError, r"max_hops=-2.*>= 0"):
            resolve_dependency_graph(view, ["a.py"], max_hops=-2)
        with self.assertRaisesRegex(ValueError, r"max_package_siblings=-3.*>= 0"):
            resolve_dependency_graph(view, ["a.py"], max_package_siblings=-3)
        with self.assertRaisesRegex(TypeError, r"tuple.*MappingProxyType"):
            TreeSnapshotView(
                paths=frozenset({"a.py"}),
                blob_oids=("bad",),  # type: ignore[arg-type]
                read_text_fn=lambda _: "",
            )
        with self.assertRaisesRegex(ValueError, r"a\\x00b.*POSIX path"):
            normalize_repo_path("a\x00b")
        with self.assertRaisesRegex(ValueError, r"\.\./secret.*POSIX path"):
            normalize_repo_path("../secret")

        # Long JS comment (>32 chars) between `return` and regex containing `/*`.
        js_src = (
            "function f() {\n"
            "  return /* a very long comment exceeding thirty-two bytes!! */ /foo/*bar/g;\n"
            "}\n"
            "import './real_dep';\n"
        )
        self.assertEqual(extract_ts_js_specifiers(js_src), ("./real_dep",))

        # Multiline parenthesized Python fallback `from . import (...)`.
        py_broken = (
            "from . import (\n"
            "    sib_a,  # first\n"
            "    sib_b as b_alias,\n"
            ")\n"
            "def broken(:\n"
        )
        py_specs = extract_python_imports(py_broken)
        self.assertEqual(len(py_specs), 1)
        self.assertEqual(py_specs[0].imported_names, ("sib_a", "sib_b"))

        # Java 15+ text blocks (including escaped `\"`) & C++11 raw strings.
        java_src = (
            "import real.RealDep;\n"
            "class T {\n"
            '  String s = """\n'
            '    /* fake\n'
            '    import fake.Shadow;\n'
            '    \\"\\"\\"\n'
            '    """;\n'
            "}\n"
            "import real.AfterDep;\n"
        )
        self.assertEqual(
            extract_jvm_imports(java_src, is_kotlin=False),
            ("real.RealDep", "real.AfterDep"),
        )
        cpp_src = (
            '#include "real_a.h"\n'
            'const char* s = R"DELIM(/* fake\n'
            '#include "fake.h"\n'
            ')DELIM";\n'
            '#include "real_b.h"\n'
        )
        self.assertEqual(
            extract_cpp_includes(cpp_src), ("real_a.h", "real_b.h"))


if __name__ == "__main__":
    unittest.main()
