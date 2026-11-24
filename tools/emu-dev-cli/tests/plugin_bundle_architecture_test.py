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
"""AST boundary, export surface, and fixture self-tests for plugin_bundle."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import sys
import tempfile
import unittest

import install.plugin_bundle as pb
from testlib.plugin_bundle_fixtures import (
    build_write_guarded_fs,
    can_create_symlinks,
    diff_snapshots,
    snapshot_tree,
)

REPO_TOOL_ROOT: Path = Path(__file__).resolve().parents[1]
INSTALL_SRC_DIR: Path = REPO_TOOL_ROOT / "src" / "install"
PURE_BUNDLE_SRCS: tuple[Path, ...] = (
    INSTALL_SRC_DIR / "plugin_bundle_stamp.py",
    INSTALL_SRC_DIR / "plugin_bundle_manifest.py",
    INSTALL_SRC_DIR / "plugin_bundle_core.py",
)
SHELL_BUNDLE_SRCS: tuple[Path, ...] = (
    INSTALL_SRC_DIR / "plugin_bundle_fs.py",
    INSTALL_SRC_DIR / "plugin_bundle_ops.py",
    INSTALL_SRC_DIR / "plugin_bundle_copy.py",
    INSTALL_SRC_DIR / "plugin_bundle.py",
)

_FS_CAPABLE_NAMES: frozenset[str] = frozenset({
    "os",
    "shutil",
    "stat",
    "pathlib",
    "Path",
    "open",
    "lstat",
    "readlink",
    "read_bytes",
    "listdir",
    "unlink",
    "rmtree",
    "rmdir",
    "write_text",
    "copy2",
    "resolve",
    "mkdir",
    "chmod",
    "DEFAULT_FS",
    "PluginBundleFs",
})


def _collect_defined_functions(paths: tuple[Path, ...]) -> frozenset[str]:
    names: set[str] = set()
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for stmt in tree.body:
            if isinstance(stmt, ast.FunctionDef):
                names.add(stmt.name)
    return frozenset(names)


def _find_pure_boundary_violations(
    tree: ast.Module,
    *,
    shell_functions: frozenset[str],
    shell_classes: frozenset[str],
    forbidden_names: frozenset[str],
) -> list[str]:
    """Audits non-shell FunctionDef/ClassDef bodies for forbidden I/O refs."""
    violations: list[str] = []
    for stmt in tree.body:
        if (isinstance(stmt, ast.FunctionDef) and
                stmt.name not in shell_functions):
            scope = f"pure function {stmt.name}"
        elif (isinstance(stmt, ast.ClassDef) and
              stmt.name not in shell_classes):
            scope = f"pure class {stmt.name}"
        else:
            continue
        for body_stmt in stmt.body:
            for node in ast.walk(body_stmt):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    violations.append(
                        f"{scope} contains import at line {node.lineno}")
                elif isinstance(node, ast.Name) and node.id in forbidden_names:
                    violations.append(
                        f"{scope} references {node.id} at line {node.lineno}")
                elif (isinstance(node, ast.Attribute) and
                      node.attr in forbidden_names):
                    violations.append(
                        f"{scope} accesses .{node.attr} at line {node.lineno}")
    return violations


class SnapshotAndWriteGuardSelfTest(unittest.TestCase):
    """Suite 0: Self-tests for snapshot oracle and write-guarded fs."""

    def test_snapshot_detects_byte_add_delete_and_type_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            (root / "a.txt").write_bytes(b"hello")
            (root / "sub").mkdir()
            snap0 = snapshot_tree(root)
            self.assertEqual(diff_snapshots(snap0, snapshot_tree(root)), [])

            (root / "a.txt").write_bytes(b"hellO")
            self.assertTrue(diff_snapshots(snap0, snapshot_tree(root)))
            (root / "a.txt").write_bytes(b"hello")
            self.assertEqual(diff_snapshots(snap0, snapshot_tree(root)), [])

            (root / "extra.txt").write_bytes(b"x")
            self.assertTrue(diff_snapshots(snap0, snapshot_tree(root)))
            (root / "extra.txt").unlink()
            (root / "sub").rmdir()
            self.assertTrue(diff_snapshots(snap0, snapshot_tree(root)))

    def test_snapshot_does_not_follow_symlinks_dangling_or_loops(self) -> None:
        if not can_create_symlinks():
            self.skipTest("Symlinks unavailable on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("v1", encoding="utf-8")

            tree = base / "tree"
            tree.mkdir()
            os.symlink(outside, tree / "dir_link")
            os.symlink(base / "does_not_exist", tree / "dangling")
            os.symlink(tree / "loop_b", tree / "loop_a")
            os.symlink(tree / "loop_a", tree / "loop_b")

            snap_before = snapshot_tree(tree)
            self.assertEqual(snap_before["dir_link"].kind, "symlink")
            self.assertEqual(snap_before["dangling"].kind, "symlink")
            self.assertEqual(snap_before["loop_a"].kind, "symlink")
            self.assertNotIn("dir_link/secret.txt", snap_before)

            (outside / "secret.txt").write_text("v2", encoding="utf-8")
            self.assertEqual(
                diff_snapshots(snap_before, snapshot_tree(tree)),
                [],
            )

            os.unlink(tree / "dangling")
            os.symlink(base / "other_missing", tree / "dangling")
            self.assertTrue(diff_snapshots(snap_before, snapshot_tree(tree)))

            os.unlink(tree / "dangling")
            (tree / "dangling").write_text("regular", encoding="utf-8")
            self.assertTrue(diff_snapshots(snap_before, snapshot_tree(tree)))

    def test_write_guard_blocks_outside_writes_deletes_and_chmod(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            allowed = base / "allowed"
            allowed.mkdir()
            outside = base / "outside"
            outside.mkdir()
            outside_file = outside / "file.txt"
            outside_file.write_text("keep", encoding="utf-8")
            inside_src = allowed / "src.txt"
            inside_src.write_text("ok", encoding="utf-8")

            guarded = build_write_guarded_fs([allowed], pb.DEFAULT_FS)
            guarded.write_text(allowed / "ok.txt", "inside\n")
            self.assertEqual(
                (allowed / "ok.txt").read_text(encoding="utf-8"),
                "inside\n",
            )

            with self.assertRaisesRegex(AssertionError, "write_text"):
                guarded.write_text(outside / "bad.txt", "boom")
            with self.assertRaisesRegex(AssertionError, "copy2"):
                guarded.copy2(inside_src, outside / "bad_copy.txt")
            with self.assertRaisesRegex(AssertionError, "unlink"):
                guarded.unlink(outside_file)
            with self.assertRaisesRegex(AssertionError, "rmtree"):
                guarded.rmtree(outside)
            with self.assertRaisesRegex(AssertionError, "rmdir"):
                guarded.rmdir(outside)
            with self.assertRaisesRegex(AssertionError, "mkdir"):
                guarded.mkdir(outside / "new_dir")
            with self.assertRaisesRegex(AssertionError, "chmod"):
                guarded.chmod(outside_file, 0o755)
            self.assertEqual(outside_file.read_text(encoding="utf-8"), "keep")


class ModuleContractAndAstBoundaryTest(unittest.TestCase):
    """Suite 5: Stdlib-only, zero side effects, AST boundary, and `__all__`."""

    def _assert_common_module_invariants(
            self,
            src_path: Path,
            *,
            allowed_internal_prefix: str,
            allowed_internal_exact: frozenset[str] | None,
            forbidden_imports: frozenset[str],
            allowed_top_calls: frozenset[str],
            forbidden_os_attrs: frozenset[str] = frozenset(),
    ) -> ast.Module:
        tree = ast.parse(
            src_path.read_text(encoding="utf-8"),
            filename=str(src_path),
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    self.assertIn(top, sys.stdlib_module_names, msg=alias.name)
                    self.assertNotIn(top, forbidden_imports, msg=alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(
                    node.level,
                    0,
                    msg=f"Relative import in {src_path.name}:{node.lineno}",
                )
                mod = node.module or ""
                is_allowed_internal = (mod in allowed_internal_exact if
                                       allowed_internal_exact is not None else
                                       mod.startswith(allowed_internal_prefix))
                if not is_allowed_internal:
                    top = mod.split(".", 1)[0]
                    self.assertIn(top, sys.stdlib_module_names, msg=mod)
                    self.assertNotIn(top, forbidden_imports, msg=mod)
            elif isinstance(node, ast.Name):
                self.assertNotIn(
                    node.id,
                    {"__import__", "__file__", "eval", "exec"},
                )
            elif isinstance(node, ast.Attribute) and forbidden_os_attrs:
                if isinstance(node.value, ast.Name) and node.value.id == "os":
                    self.assertNotIn(
                        node.attr,
                        forbidden_os_attrs,
                        msg=f"{src_path.name}:{node.lineno}",
                    )

        allowed_stmts = (
            ast.Import,
            ast.ImportFrom,
            ast.Assign,
            ast.AnnAssign,
            ast.FunctionDef,
            ast.ClassDef,
        )
        for idx, stmt in enumerate(tree.body):
            if (idx == 0 and isinstance(stmt, ast.Expr) and
                    isinstance(stmt.value, ast.Constant)):
                continue
            self.assertIsInstance(
                stmt,
                allowed_stmts,
                msg=
                f"Disallowed top-level stmt in {src_path.name}:{stmt.lineno}",
            )
            if (isinstance(stmt, (ast.Assign, ast.AnnAssign)) and
                    stmt.value is not None):
                for sub in ast.walk(stmt.value):
                    if isinstance(sub, ast.Call):
                        fn = sub.func
                        if isinstance(fn, ast.Name):
                            fname = fn.id
                        elif isinstance(fn, ast.Attribute):
                            fname = fn.attr
                        else:
                            fname = ""
                        self.assertIn(
                            fname,
                            allowed_top_calls,
                            msg=(f"Top-level call {fname} in "
                                 f"{src_path.name}:{sub.lineno}"),
                        )
        return tree

    def test_pure_modules_are_strictly_stdlib_and_zero_io(self) -> None:
        shell_funcs = _collect_defined_functions(SHELL_BUNDLE_SRCS)
        self.assertIn("plan_pstack_reconciliation", shell_funcs)
        forbidden_imports = frozenset({
            "importlib",
            "os",
            "shutil",
            "stat",
            "pathlib",
            "io",
            "tempfile",
            "subprocess",
        })
        allowed_pure_siblings = frozenset({
            "install.plugin_bundle_stamp",
            "install.plugin_bundle_manifest",
            "install.plugin_bundle_core",
        })
        for src_path in PURE_BUNDLE_SRCS:
            with self.subTest(module=src_path.name):
                tree = self._assert_common_module_invariants(
                    src_path,
                    allowed_internal_prefix="",
                    allowed_internal_exact=allowed_pure_siblings,
                    forbidden_imports=forbidden_imports,
                    allowed_top_calls=frozenset({"frozenset", "compile"}),
                )
                violations = _find_pure_boundary_violations(
                    tree,
                    shell_functions=frozenset(),
                    shell_classes=frozenset(),
                    forbidden_names=_FS_CAPABLE_NAMES | shell_funcs,
                )
                self.assertEqual(violations, [], msg="\n".join(violations))

    def test_shell_modules_contract_and_curated_all_exports(self) -> None:
        for src_path in SHELL_BUNDLE_SRCS:
            with self.subTest(module=src_path.name):
                self._assert_common_module_invariants(
                    src_path,
                    allowed_internal_prefix="install.plugin_bundle_",
                    allowed_internal_exact=None,
                    forbidden_imports=frozenset({"importlib"}),
                    allowed_top_calls=frozenset({"frozenset",
                                                 "PluginBundleFs"}),
                    forbidden_os_attrs=frozenset({"stat", "walk", "scandir"}),
                )

        self.assertFalse(hasattr(pb, "IO_SHELL_FUNCTIONS"))
        self.assertIsInstance(pb.__all__, tuple)
        self.assertEqual(len(pb.__all__), len(set(pb.__all__)))
        required_facade_api = {
            "ALLOWED_PLUGIN_JSON_KEYS",
            "DEFAULT_FS",
            "REFRESH_DUE",
            "REFRESH_NOT_DUE",
            "REFRESH_UNKNOWN",
            "WATCHED_CLI_SRC_RELPATHS",
            "WATCHED_CLI_UI_ASSET_GLOBS",
            "BundleProblem",
            "DecisionOrigin",
            "EffectiveMode",
            "EntryKind",
            "FilteredManifestResult",
            "InstallExecutionResult",
            "InstallOutcome",
            "ModeDecision",
            "ParsedPluginStamp",
            "PluginBundleFs",
            "PluginBundleSpec",
            "PluginInstallStamp",
            "PstackReconciliationPlan",
            "RefreshDecision",
            "RefreshState",
            "SiblingKind",
            "SkillBundleManifest",
            "SkillManifest",
            "SkillManifestEntry",
            "SkillSlugEntry",
            "StampKind",
            "StatusInspectionResult",
            "UpstreamEntry",
            "UpstreamManifest",
            "build_skill_bundle_manifest",
            "compute_expected_plugin_stamp",
            "compute_plugin_install_stamp",
            "decide_pstack_skills_mode",
            "execute_reconciled_install",
            "filter_plugin_manifest",
            "format_invalidated_version",
            "inspect_installed_plugin_status",
            "is_valid_skill_dir_name",
            "parse_first_party_shared_manifest",
            "parse_plugin_install_stamp",
            "parse_upstream_manifest",
            "plan_pstack_reconciliation",
        }
        self.assertTrue(required_facade_api <= set(pb.__all__))
        for internal_sym in (
                "copy_plugin_tree",
                "CopyTreeResult",
                "load_filtered_source_plugin_json",
                "TextReadResult",
                "LoadedManifestsResult",
        ):
            self.assertNotIn(internal_sym, pb.__all__)
        for name in pb.__all__:
            self.assertTrue(
                hasattr(pb, name),
                msg=f"Missing export on plugin_bundle: {name}",
            )

    def test_ast_boundary_checker_catches_all_five_bypass_patterns(
            self) -> None:
        shell_funcs = _collect_defined_functions(SHELL_BUNDLE_SRCS)
        forbidden = _FS_CAPABLE_NAMES | shell_funcs
        bypass_snippets = [
            (
                "shell_helper_call",
                "def pure_fn():\n    return classify_entry(None)\n",
            ),
            (
                "default_fs_access",
                "def pure_fn():\n    return DEFAULT_FS\n",
            ),
            (
                "class_attr_fs_bypass",
                "class PureCls:\n    def f(self, x):\n"
                "        return x.read_bytes()\n",
            ),
            (
                "inline_import_bypass",
                "def pure_fn():\n    import os\n    return os\n",
            ),
            (
                "class_inline_import",
                "class PureCls:\n    def f(self):\n"
                "        from pathlib import Path\n        return Path\n",
            ),
        ]
        for label, code in bypass_snippets:
            with self.subTest(bypass=label):
                found = _find_pure_boundary_violations(
                    ast.parse(code),
                    shell_functions=shell_funcs,
                    shell_classes=frozenset({"PluginBundleFs"}),
                    forbidden_names=forbidden,
                )
                self.assertTrue(found, msg=f"Bypass not caught: {label}")

    def test_single_shared_expected_stamp_helper(self) -> None:
        installer_paths = (
            REPO_TOOL_ROOT / "src" / "install" / "plugin_bundle_installer.py",
            REPO_TOOL_ROOT / "src" / "install" / "plugin_installer_config.py",
            REPO_TOOL_ROOT / "src" / "commands" / "harness" /
            "plugin_installer.py",
        )
        pi_direct_stamp_calls: set[str] = set()
        for pi_path in installer_paths:
            pi_tree = ast.parse(
                pi_path.read_text(encoding="utf-8"),
                filename=str(pi_path),
            )
            for stmt in pi_tree.body:
                if isinstance(stmt, ast.FunctionDef):
                    for node in ast.walk(stmt):
                        if isinstance(node, ast.Call):
                            fn = node.func
                            if isinstance(fn, ast.Attribute):
                                name = fn.attr
                            elif isinstance(fn, ast.Name):
                                name = fn.id
                            else:
                                name = ""
                            if name in (
                                    "compute_plugin_install_stamp",
                                    "compute_expected_plugin_stamp",
                            ):
                                pi_direct_stamp_calls.add(
                                    f"{pi_path.name}:{stmt.name}")
        self.assertEqual(pi_direct_stamp_calls, set())

        callers_of_expected_stamp: set[str] = set()
        for src_path in SHELL_BUNDLE_SRCS:
            tree = ast.parse(
                src_path.read_text(encoding="utf-8"),
                filename=str(src_path),
            )
            for stmt in tree.body:
                if isinstance(stmt, ast.FunctionDef):
                    for node in ast.walk(stmt):
                        if isinstance(node, ast.Call):
                            fn = node.func
                            if isinstance(fn, ast.Attribute):
                                name = fn.attr
                            elif isinstance(fn, ast.Name):
                                name = fn.id
                            else:
                                name = ""
                            if name == "compute_expected_plugin_stamp":
                                callers_of_expected_stamp.add(
                                    f"{src_path.name}:{stmt.name}")
        self.assertEqual(
            len(callers_of_expected_stamp),
            1,
            msg=str(callers_of_expected_stamp),
        )

    def test_static_scan_zero_banned_stdlib_mocks_in_new_tests(self) -> None:
        tests_dir = REPO_TOOL_ROOT / "tests"
        test_files = [
            tests_dir / "plugin_bundle_architecture_test.py",
            tests_dir / "plugin_bundle_core_test.py",
            tests_dir / "plugin_bundle_fs_test.py",
            tests_dir / "plugin_bundle_installer_test.py",
            tests_dir / "plugin_bundle_containment_test.py",
            tests_dir / "plugin_bundle_faults_test.py",
            tests_dir / "plugin_bundle_status_stamp_test.py",
            tests_dir / "plugin_bundle_test.py",
            tests_dir / "plugin_bundle_loader_contract_test.py",
            tests_dir / "testlib" / "plugin_bundle_fixtures.py",
        ]
        for tf in test_files:
            self.assertTrue(
                tf.is_file(),
                msg=f"Missing required P1 test file: {tf}",
            )
            tree = ast.parse(tf.read_text(encoding="utf-8"), filename=str(tf))
            for node in ast.walk(tree):
                if (isinstance(node, ast.ImportFrom) and
                        node.module == "unittest.mock"):
                    self.fail(f"unittest.mock import forbidden in "
                              f"{tf.name}:{node.lineno}")
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(
                            "mock",
                            alias.name,
                            msg=f"mock import in {tf.name}:{node.lineno}",
                        )


if __name__ == "__main__":
    unittest.main()
