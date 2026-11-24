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
"""AST-based architecture ratchet tests for `tools/emu-dev-cli`.

Delegates declarative policy tables, literal AST parsing, multi-root import
resolution, and bidirectional tightness checks to `core.architecture_policies`.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import warnings

from core import architecture_policies as ap
from testlib.repo_tree import is_bazel_generated_path

# Non-dereferencing root keeps runfiles resolution inside the Bazel sandbox.
REPO_ROOT: Path = Path(__file__).absolute().parents[2]

_MOCK_PROBE_TOKENS: tuple[str, ...] = (
    "_mock_name",
    "assert_called",
    "resolve_ui_hook",
    "register_ui_hook",
    "_resolve_patched_adb_cmd",
    "_resolve_emulator_executable_fn",
)
_CORE_ONLY_PROBE_TOKENS: tuple[str, ...] = ("FakeProcessRunner", "_auth_status")


def iter_all_python_files(root: Path = REPO_ROOT) -> list[Path]:
    """Returns sorted `.py` files under `root` excluding caches/bootstrap."""
    out: list[Path] = []
    for path in sorted(root.rglob("*.py")):
        parts = path.relative_to(root).parts
        if "__pycache__" in parts or is_bazel_generated_path(parts):
            continue
        out.append(path)
    return out


def iter_non_test_python_files(root: Path = REPO_ROOT) -> list[Path]:
    """Returns sorted non-test `.py` files under `root`."""
    return [
        p for p in iter_all_python_files(root)
        if "tests" not in p.relative_to(root).parts and
        not p.name.endswith("_test.py")
    ]


def iter_test_python_files(root: Path = REPO_ROOT) -> list[str]:
    """Returns sorted test file rel-paths matching Bazel test globs."""
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    found: list[str] = []
    for path in sorted(tests_dir.rglob("*.py")):
        parts = path.relative_to(root).parts
        if "__pycache__" in parts or "testlib" in parts:
            continue
        if path.name.endswith("_test.py") or path.name.startswith("test_"):
            found.append(path.relative_to(root).as_posix())
    return found


def scan_repository_ast(root: Path = REPO_ROOT) -> dict[str, ap.FileAstReport]:
    """Scans non-test `.py` files using a multi-root module resolver."""
    files = iter_non_test_python_files(root)
    py_index = frozenset(p.relative_to(root).as_posix() for p in files)
    resolver = ap.CanonicalModuleResolver(py_index)
    reports: dict[str, ap.FileAstReport] = {}
    for file_path in files:
        rel = file_path.relative_to(root).as_posix()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            reports[rel] = ap.analyze_python_source(
                file_path.read_text(encoding="utf-8"),
                rel_path=rel,
                resolver=resolver,
            )
    return reports


def _starlark_calls(tree: ast.Module, name: str) -> list[ast.Call]:
    return [
        n for n in ast.walk(tree) if isinstance(n, ast.Call) and
        isinstance(n.func, ast.Name) and n.func.id == name
    ]


def _starlark_kw(call: ast.Call, arg_name: str) -> ast.AST | None:
    return next((kw.value for kw in call.keywords if kw.arg == arg_name), None)


def _str_literals(node: ast.AST) -> set[str]:
    return {
        n.value
        for n in ast.walk(node)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }


def _discover_command_modules(commands_dir: Path) -> set[str]:
    """Discovers top-level command modules/packages under `src/commands/`."""
    found: set[str] = set()
    for entry in sorted(commands_dir.iterdir()):
        if entry.name.startswith("_") or entry.name == "__pycache__":
            continue
        if entry.is_dir() and (entry / "__init__.py").is_file():
            found.add(entry.name)
        elif entry.is_file() and entry.suffix == ".py":
            found.add(entry.stem)
    return found


def _extract_main_registrations(
    main_py: Path,) -> tuple[set[str], dict[str, str]]:
    """Extracts subcommand registrations from `src/__main__.py` `main()`."""
    tree = ast.parse(main_py.read_text(encoding="utf-8"), "src/__main__.py")
    registered: set[str] = set()
    bound_classes: dict[str, str] = {}
    for stmt in tree.body:
        if not (isinstance(stmt, ast.FunctionDef) and stmt.name == "main"):
            continue
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if (isinstance(fn, ast.Attribute) and
                    fn.attr == "register_parser" and
                    isinstance(fn.value, ast.Name)):
                registered.add(fn.value.id)
            elif (isinstance(fn, ast.Name) and fn.id == "bind_command" and
                  len(node.args) >= 2 and isinstance(node.args[1], ast.Call)):
                ctor = node.args[1].func
                if (isinstance(ctor, ast.Attribute) and
                        isinstance(ctor.value, ast.Name)):
                    registered.add(ctor.value.id)
                    bound_classes[ctor.value.id] = ctor.attr
    return registered, bound_classes


def _test_label(rel_path: str) -> str:
    stem = rel_path.replace("tests/", "").replace("/", "_").replace(".py", "")
    return f":{stem}"


def _is_source_directory_edge(edge: ap.ResolvedImportEdge) -> bool:
    if edge.is_dynamic:
        return False
    pref = "commands.source_directory"
    if edge.base_module == pref or edge.base_module.startswith(f"{pref}."):
        return True
    if any(t == pref or t.startswith(f"{pref}.")
           for t in edge.symbol_qualified_modules):
        return True
    return "src/commands/source_directory.py" in edge.canonical_target_paths


class ArchitectureRatchetTest(unittest.TestCase):
    """Enforces AST-level architectural ratchets across `tools/emu-dev-cli`."""

    reports: dict[str, ap.FileAstReport]
    existing_paths: frozenset[str]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.reports = scan_repository_ast(REPO_ROOT)
        cls.existing_paths = frozenset(cls.reports.keys())

    def test_runfiles_tree_data_completeness(self) -> None:
        test_files = iter_test_python_files(REPO_ROOT)
        self.assertGreaterEqual(len(test_files), 30)
        for req in ("BUILD.bazel", "install.py", "perf_probe/BUILD.bazel",
                    "perf_probe/build_apk.py", "src/lib/formal/__init__.py",
                    "tests/formal/__init__.py"):
            self.assertTrue((REPO_ROOT / req).is_file(), f"Missing {req}")

    def test_policies_file_parses_via_literal_ratchet_spec(self) -> None:
        pol = REPO_ROOT / "src" / "core" / "architecture_policies.py"
        spec = ap.extract_literal_ratchet_spec(
            pol.read_text(encoding="utf-8"),
            filename="src/core/architecture_policies.py")
        attrs = (
            "ALL_EXIT_CEILINGS",
            "AUTHORIZED_ADAPTER_CEILING_CAPS",
            "AUTHORIZED_DYNAMIC_BOOTSTRAP_PATHS",
            "LAYER_IMPORT_POLICIES",
            "LEGACY_COMMAND_DYNAMIC_IMPORT_PATHS",
            "LEGACY_SOURCE_DIRECTORY_IMPORTERS",
            "LEGACY_UNRATCHETED_LIB_MODULES",
            "LIBRARY_EXIT_CEILINGS",
            "OVERSIZED_LEGACY_FILE_MAX_LOC",
            "RAW_SUBPROCESS_CEILINGS",
            "RETIRED_PATHS",
            "SYS_PATH_MUTATION_CEILINGS",
            "__PURE_ZERO_IO__",
        )
        for name in attrs:
            self.assertIn(name, spec)
            self.assertEqual(spec[name], getattr(ap, name), f"Drift in {name}")
        caps = ap.AUTHORIZED_ADAPTER_CEILING_CAPS
        for key in ("RAW_SUBPROCESS_CEILINGS", "SYS_PATH_MUTATION_CEILINGS",
                    "LIBRARY_EXIT_CEILINGS", "ALL_EXIT_CEILINGS"):
            self.assertLessEqual(sum(getattr(ap, key).values()), caps[key])

    def test_zero_unencoded_subprocess_text_calls(self) -> None:
        offenders = {
            rel: rep.unencoded_text_lines
            for rel, rep in self.reports.items()
            if rep.unencoded_text_lines
        }
        violations = ap.find_ceiling_violations(
            offenders, {},
            category="unencoded subprocess text=True call(s)",
            remediation="Use ProcessRunner or pass encoding='utf-8'.")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_raw_subprocess_calls_match_exact_ratchet_ceilings(self) -> None:
        actual = {
            r: len(rep.subprocess_lines)
            for r, rep in self.reports.items()
            if rep.subprocess_lines
        }
        ap.assert_exact_ratchet_tightness(
            actual,
            ap.RAW_SUBPROCESS_CEILINGS,
            self.existing_paths,
            category="raw subprocess call(s)",
            remediation="Inject ProcessRunner from core.process.")

    def test_sys_path_mutations_match_exact_ratchet_ceilings(self) -> None:
        actual = {
            r: len(rep.sys_path_lines)
            for r, rep in self.reports.items()
            if rep.sys_path_lines
        }
        ap.assert_exact_ratchet_tightness(
            actual,
            ap.SYS_PATH_MUTATION_CEILINGS,
            self.existing_paths,
            category="sys.path mutation(s)",
            remediation="Import via standard module resolution from src/.")

    def test_library_modules_do_not_call_sys_exit(self) -> None:
        lib_exits = {
            r: len(rep.exit_lines)
            for r, rep in self.reports.items()
            if r.startswith(ap.LIBRARY_DIR_PREFIXES) and rep.exit_lines
        }
        ap.assert_exact_ratchet_tightness(
            lib_exits,
            ap.LIBRARY_EXIT_CEILINGS,
            self.existing_paths,
            category="process exit call(s) in library code",
            remediation="Raise EmuCliError from core.errors.")

    def test_all_non_test_exit_calls_match_exact_ratchet_ceilings(self) -> None:
        actual = {
            r: len(rep.exit_lines)
            for r, rep in self.reports.items()
            if rep.exit_lines
        }
        ap.assert_exact_ratchet_tightness(
            actual,
            ap.ALL_EXIT_CEILINGS,
            self.existing_paths,
            category="sys.exit()/exit() call(s)",
            remediation="Raise EmuCliError or return an integer exit code.")

    def test_layer_import_policies_and_pure_zero_io_modules(self) -> None:
        missing = sorted(p for p in ap.LEGACY_UNRATCHETED_LIB_MODULES
                         if p not in self.existing_paths)
        self.assertEqual(missing, [], f"Stale legacy entries: {missing}")
        lib_init = (REPO_ROOT / "src/lib/__init__.py").read_text("utf-8")
        exports = {"lib": ap.extract_package_all_exports(lib_init)}
        errs = ap.validate_layer_imports(
            self.reports,
            ap.LAYER_IMPORT_POLICIES,
            sys.stdlib_module_names,
            authorized_dynamic_paths=ap.AUTHORIZED_DYNAMIC_BOOTSTRAP_PATHS,
            package_exports=exports)
        self.assertEqual(errs, [], "\n".join(errs))

        allowed_dyn = (ap.AUTHORIZED_DYNAMIC_BOOTSTRAP_PATHS |
                       ap.LEGACY_COMMAND_DYNAMIC_IMPORT_PATHS)
        bad_dyn = sorted(r for r, rep in self.reports.items()
                         if rep.dynamic_import_lines and r not in allowed_dyn)
        self.assertEqual(bad_dyn, [],
                         f"Unauthorized dynamic imports: {bad_dyn}")

        pure = sorted(
            r for r, rep in self.reports.items() if rep.markers.pure_zero_io)
        self.assertGreaterEqual(len(pure), 1)
        for rel in pure:
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            io_errs = ap.validate_pure_zero_io_module(src, rel)
            self.assertEqual(io_errs, [], "\n".join(io_errs))

    def test_zero_src_prefixed_imports_across_entire_repo(self) -> None:
        hits: list[str] = []
        for path in iter_all_python_files(REPO_ROOT):
            rel = path.relative_to(REPO_ROOT).as_posix()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                warnings.simplefilter("ignore", DeprecationWarning)
                rep = ap.analyze_python_source(path.read_text(encoding="utf-8"),
                                               rel_path=rel)
            for edge in rep.import_edges:
                if edge.is_src_prefixed:
                    hits.append(f"{rel}:L{edge.lineno}: {edge.base_module}")
        self.assertEqual(hits, [], "\n".join(hits))

    def test_legacy_source_directory_importers_match_closed_set(self) -> None:
        actual = frozenset(
            r for r, rep in self.reports.items()
            if r != "src/commands/source_directory.py" and any(
                _is_source_directory_edge(e) for e in rep.import_edges))
        self.assertEqual(actual, ap.LEGACY_SOURCE_DIRECTORY_IMPORTERS)

    def test_oversized_file_loc_monotonic_upper_bound(self) -> None:
        loc_by_file = {r: rep.line_count for r, rep in self.reports.items()}
        errs = ap.find_oversized_file_violations(
            loc_by_file,
            ap.OVERSIZED_LEGACY_FILE_MAX_LOC,
            default_max_loc=ap.DEFAULT_MAX_FILE_LOC)
        self.assertEqual(errs, [], "\n".join(errs))

    def test_core_web_scaffolding_is_layered_and_clean(self) -> None:
        web = {
            r: rep
            for r, rep in self.reports.items()
            if r.startswith("src/core/web/")
        }
        self.assertGreaterEqual(len(web), 7)
        for rel, rep in web.items():
            self.assertEqual(rep.subprocess_lines, (), rel)
            self.assertEqual(rep.sys_path_lines, (), rel)
            self.assertEqual(rep.exit_lines, (), rel)
            bad = rep.imported_modules & {"commands", "workflows", "yaml"}
            self.assertEqual(bad, frozenset(), f"{rel}: {bad}")

    def test_build_bazel_bijective_test_registration_and_layout(self) -> None:
        perf_tree = ast.parse(
            (REPO_ROOT / "perf_probe/BUILD.bazel").read_text("utf-8"),
            "perf_probe/BUILD.bazel")
        exported: set[str] = set()
        for call in _starlark_calls(perf_tree, "exports_files"):
            if call.args:
                exported |= _str_literals(call.args[0])
        self.assertTrue({"BUILD.bazel", "build_apk.py"}.issubset(exported))

        bt = ast.parse((REPO_ROOT / "BUILD.bazel").read_text("utf-8"),
                       "BUILD.bazel")
        assigns = {
            s.targets[0].id: s.value
            for s in bt.body
            if isinstance(s, ast.Assign) and len(s.targets) == 1 and
            isinstance(s.targets[0], ast.Name)
        }
        self.assertEqual(set(ast.literal_eval(assigns["TEST_GLOB_PATTERNS"])),
                         {"tests/**/*_test.py", "tests/**/test_*.py"})
        excl = ast.literal_eval(assigns["STANDALONE_TEST_EXCLUDES"])
        targets = ast.literal_eval(assigns["STANDALONE_TEST_TARGETS"])
        self.assertEqual({_test_label(p) for p in excl}, set(targets))
        core_excl = ast.literal_eval(assigns["CORE_ONLY_EXCLUDED_TESTS"])
        self.assertIn("tests/core/architecture_ratchet_test.py", core_excl)
        self.assertIn("tests/core/emu_core_import_test.py", core_excl)

        libs = {
            ast.literal_eval(_starlark_kw(c, "name")): c
            for c in _starlark_calls(bt, "py_library")
            if _starlark_kw(c, "name") is not None
        }
        for name in ("emu_core", "emu_core_testlib", "emu_dev_cli_lib",
                     "emu_dev_cli_testlib"):
            self.assertIn(name, libs)
        cli_srcs = _starlark_kw(libs["emu_dev_cli_lib"], "srcs")
        self.assertIsNotNone(cli_srcs)
        cli_excl: set[str] = set()
        for sub in ast.walk(cli_srcs):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and
                    sub.func.id == "glob"):
                ex_kw = _starlark_kw(sub, "exclude")
                if ex_kw is not None:
                    cli_excl |= _str_literals(ex_kw)
        self.assertTrue({"src/core/**", "src/clients/**"}.issubset(cli_excl))
        self.assertIn(
            ":emu_core",
            _str_literals(_starlark_kw(libs["emu_dev_cli_lib"], "deps")))

        # Verify PY_TEST_EXCLUDES contains only tests/testlib/** + standalone.
        py_excl_lits = _str_literals(assigns["PY_TEST_EXCLUDES"])
        self.assertEqual(py_excl_lits, {"tests/testlib/**"})
        self.assertIn(
            "STANDALONE_TEST_EXCLUDES",
            {
                n.id
                for n in ast.walk(assigns["PY_TEST_EXCLUDES"])
                if isinstance(n, ast.Name)
            },
        )

        # Verify standalone py_test rule exists for every STANDALONE_TEST_TARGET.
        standalone_rules = {
            ":" + ast.literal_eval(_starlark_kw(c, "name"))
            for c in _starlark_calls(bt, "py_test")
            if _starlark_kw(c, "name") is not None and
            isinstance(_starlark_kw(c, "name"), ast.Constant)
        }
        self.assertTrue(set(targets).issubset(standalone_rules))

        # Verify comprehension binds py_test(...) directly over _ALL_PY_TEST_SRCS.
        has_all_py_comp = any(
            isinstance(node, ast.ListComp) and isinstance(
                node.elt, ast.Call) and isinstance(node.elt.func, ast.Name) and
            node.elt.func.id == "py_test" and any(
                isinstance(g.iter, ast.Name) and
                g.iter.id == "_ALL_PY_TEST_SRCS"
                for g in node.generators)
            for node in ast.walk(bt))
        self.assertTrue(has_all_py_comp)

        js_tests = {
            ":" + ast.literal_eval(_starlark_kw(c, "name"))
            for c in _starlark_calls(bt, "js_test")
            if _starlark_kw(c, "name") is not None
        }
        self.assertIn(":gerrit_ui_react_test", js_tests)
        on_disk = iter_test_python_files(REPO_ROOT)
        manual_bench = {_test_label(p) for p in on_disk if "benchmark" in p}
        non_bench = {_test_label(p) for p in on_disk if "benchmark" not in p}
        self.assertEqual(len(on_disk), len(manual_bench) + len(non_bench))
        suite_call = None
        for call in _starlark_calls(bt, "test_suite"):
            n_node = _starlark_kw(call, "name")
            if n_node and ast.literal_eval(n_node) == "all_tests":
                suite_call = call
                break
        self.assertIsNotNone(suite_call)
        suite_tests_ast = _starlark_kw(suite_call, "tests")
        suite_names = {
            n.id for n in ast.walk(suite_tests_ast) if isinstance(n, ast.Name)
        }
        self.assertIn("_ALL_PY_TEST_SRCS", suite_names)
        self.assertIn("STANDALONE_TEST_TARGETS", suite_names)
        self.assertIn(":gerrit_ui_react_test", _str_literals(suite_tests_ast))
        computed = ({
            _test_label(p)
            for p in on_disk
            if p not in set(excl) and "benchmark" not in p
        } | set(targets) | {":gerrit_ui_react_test"})
        self.assertEqual(computed, non_bench | {":gerrit_ui_react_test"})

    def test_standalone_install_py_is_importable_in_isolated_subprocess(
        self,) -> None:
        probe = ("import importlib.util, json, sys\n"
                 "sys.path.insert(0, sys.argv[2])\n"
                 "spec = importlib.util.spec_from_file_location("
                 "'_inst', sys.argv[1])\n"
                 "mod = importlib.util.module_from_spec(spec)\n"
                 "spec.loader.exec_module(mod)\n"
                 "print(json.dumps({'err': mod._IMPORT_ERROR is not None, "
                 "'ok': all(x is not None for x in (mod.installer, "
                 "mod.find_bazel_cmd, mod.ensure_codesearch_urls_config))}))\n")
        proc = subprocess.run([
            sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", probe,
            str(REPO_ROOT / "install.py"),
            str(REPO_ROOT / "src")
        ],
                              capture_output=True,
                              text=True,
                              encoding="utf-8",
                              errors="replace",
                              check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["err"])
        self.assertTrue(payload["ok"])

    def test_testlib_lazy_exports_avoid_loading_workflows(self) -> None:
        probe = ("import json, sys\n"
                 "sys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
                 "from testlib import TempGitRepo, make_fake_change\n"
                 "assert TempGitRepo and make_fake_change\n"
                 "print(json.dumps({'wf': 'testlib.workflows' in sys.modules, "
                 "'cmd': 'commands' in sys.modules}))\n")
        proc = subprocess.run([
            sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", probe,
            str(REPO_ROOT / "src"),
            str(REPO_ROOT / "tests")
        ],
                              capture_output=True,
                              text=True,
                              encoding="utf-8",
                              errors="replace",
                              check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["wf"])
        self.assertFalse(payload["cmd"])

    def test_ast_scanner_detects_synthetic_violations_with_unicode(
        self,) -> None:
        code = (
            "import os\nimport subprocess as sp\nfrom subprocess import Popen\n"
            "import sys\ndef bad(label='测试_🚀_é'):\n"
            "    sys.path.insert(0, '/tmp/测试_🚀_é')\n"
            "    sys.path += ['/tmp/extra']\n"
            "    sp.run(['echo', label], text=True)\n"
            "    Popen(['echo', label], universal_newlines=True, "
            "encoding='utf-8')\n"
            "    sys.exit(1); os._exit(2); exit(3)\n")
        rep = ap.analyze_python_source(code, rel_path="src/core/bad_🚀.py")
        self.assertEqual(len(rep.subprocess_lines), 2)
        self.assertEqual(len(rep.unencoded_text_lines), 1)
        self.assertEqual(len(rep.sys_path_lines), 2)
        self.assertEqual(len(rep.exit_lines), 3)

    def test_production_code_free_of_mock_probes_and_retired_facades(
        self,) -> None:
        for rel in sorted(ap.RETIRED_PATHS):
            self.assertFalse((REPO_ROOT / rel).exists(), f"Retired: {rel}")
        for path in iter_non_test_python_files(REPO_ROOT):
            rel = path.relative_to(REPO_ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            hits = ap.find_non_docstring_token_hits(text, rel,
                                                    _MOCK_PROBE_TOKENS)
            self.assertEqual(hits, [], f"{rel}: {hits}")
            if not rel.startswith(("src/core/", "src/clients/")):
                core_hits = ap.find_non_docstring_token_hits(
                    text, rel, _CORE_ONLY_PROBE_TOKENS)
                self.assertEqual(core_hits, [], f"{rel}: {core_hits}")

    def test_all_cli_subcommands_inherit_from_command(self) -> None:
        os.environ.setdefault("HOME", tempfile.gettempdir())
        os.environ.setdefault("USERPROFILE", tempfile.gettempdir())
        from core.command import COMMAND_INSTANCE_ATTR, Command, bind_command
        from install import installer

        legacy_funcs: list[str] = []
        for path in iter_non_test_python_files(REPO_ROOT):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if not rel.startswith("src/"):
                continue
            tree = ast.parse(path.read_text("utf-8"), filename=rel)
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and
                        isinstance(node.func, ast.Attribute) and
                        node.func.attr == "set_defaults" and
                        any(kw.arg == "func" for kw in node.keywords)):
                    legacy_funcs.append(f"{rel}:L{node.lineno}")
        self.assertEqual(legacy_funcs, [])

        discovered = _discover_command_modules(REPO_ROOT / "src/commands")
        expected = discovered | {"installer"}
        registered, bound = _extract_main_registrations(REPO_ROOT /
                                                        "src/__main__.py")
        self.assertEqual(registered, expected)

        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        subparsers = parser.add_subparsers(dest="subcommand")
        for mod_name in sorted(discovered):
            mod = importlib.import_module(f"commands.{mod_name}")
            if mod_name in bound:
                bind_command(subparsers, getattr(mod, bound[mod_name])())
                continue
            reg = mod.register_parser
            req_params = [
                p for p in inspect.signature(reg).parameters.values()
                if p.default is inspect.Parameter.empty and p.kind in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            if len(req_params) == 2:
                reg(subparsers, "linux-x86_64")
            else:
                reg(subparsers)
        installer.register_parser(subparsers)
        self.assertGreaterEqual(len(subparsers.choices), len(expected))
        for name, sp in sorted(subparsers.choices.items()):
            self.assertIsInstance(sp.get_default(COMMAND_INSTANCE_ATTR),
                                  Command, name)
            self.assertIsNone(sp.get_default("func"), name)

    def test_phase14_gerrit_ui_and_workflow_state_invariants(self) -> None:
        from commands.gerrit.services import (
            DiffService,
            GerritWorkspaceContext,
            InlineQaService,
            ReviewQueueService,
            VoteSubmitService,
        )
        from commands.gerrit.ui_server import GerritUIService
        from core.web.handler import JsonRequestHandler
        from workflows.core.state_store import WorkflowStateStore
        from workflows.core.yaml_runner import WorkflowRegistry

        self.assertEqual(GerritUIService.__bases__, (object,))
        for cls_ref in (GerritWorkspaceContext, DiffService, ReviewQueueService,
                        VoteSubmitService, InlineQaService, WorkflowStateStore,
                        WorkflowRegistry, JsonRequestHandler):
            self.assertIsNotNone(cls_ref)
        ui_src = (REPO_ROOT / "workflows/ui/server.py").read_text("utf-8")
        runner = (REPO_ROOT /
                  "workflows/core/yaml_runner.py").read_text("utf-8")
        self.assertNotIn("sys.stdout =", ui_src)
        env_key = 'os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] ='
        self.assertNotIn(env_key, ui_src)
        self.assertNotIn(env_key, runner)
        self.assertNotIn('os.environ["PYTHONPATH"] =', runner)
        sidecar = (REPO_ROOT / "harness/plugin/sidecars/aemu_harness_ui/"
                   "server.py").read_text("utf-8")
        self.assertIn("class HarnessSidecarHandler(JsonRequestHandler):",
                      sidecar)

    def test_phase15_dry_verifiers_and_testlib(self) -> None:
        from clients.git_service import FakeGitService, GitService
        from clients.git_service import ProdGitService
        from commands.crash.list_crashes import CrashQuery
        from commands.crash.utils import CrashMetadata
        from commands.gerrit.services import vote_submit_service as vss
        from core.poller import PollOutcome, poll_until
        from lib.tidy_engine import RefactoringConfig
        from testlib import TempGitRepo, WorkflowTestCase, make_fake_change
        from workflows.common.git_commit import verifier_cli as vc

        self.assertEqual(set(vc.STRATEGY_REGISTRY),
                         {"clean_tree", "change_id_present", "footer_valid"})
        for obj in (vc.CleanTreeCheckStrategy, vc.ChangeIdPresentCheckStrategy,
                    vc.FooterValidCheckStrategy, vc.run_check_strategies,
                    GitService, ProdGitService, FakeGitService, PollOutcome,
                    poll_until, CrashQuery, CrashMetadata,
                    vss.ReviewBatchConfig, RefactoringConfig, WorkflowTestCase,
                    TempGitRepo, make_fake_change):
            self.assertIsNotNone(obj)
        self.assertTrue(
            (REPO_ROOT / "tests/review_workflows_test.py").is_file())
        for retired in ("tests/review_constants_workflow_test.py",
                        "tests/review_control_flow_workflow_test.py",
                        "tests/review_duplication_workflow_test.py",
                        "tests/review_modularity_workflow_test.py",
                        "tests/review_unicode_workflow_test.py"):
            self.assertFalse((REPO_ROOT / retired).exists(), retired)


if __name__ == "__main__":
    unittest.main()
