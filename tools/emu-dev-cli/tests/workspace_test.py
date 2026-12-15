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

"""Unit tests for lib.workspace module."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SRC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"
)

from lib.workspace import (
    WorkspacePathResolver,
    _find_binary_in_bazel_bin_dir,
    _installed_binary_candidates,
    get_default_release_dir,
)
from lib.workspace_bazel import (
    find_target_src_by_convention,
    find_target_src_in_build_file,
    parse_bazel_target_label,
)


class WorkspacePathResolverTest(unittest.TestCase):
    """Tests for unified workspace path resolution."""

    def test_find_directory_custom_root(self):
        """Tests resolving directory relative to custom root."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            target_dir = Path(tmp_dir) / "hardware/generic/goldfish/tool"
            target_dir.mkdir(parents=True)

            resolver = WorkspacePathResolver(custom_roots=[tmp_dir])
            resolved = resolver.find_directory("hardware/generic/goldfish/tool")

            self.assertIsNotNone(resolved)
            self.assertEqual(resolved, target_dir)

    def test_find_file_across_registered_sources(self):
        """Tests resolving file relative to registered source directories."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "hardware/google/aemu/tools/libs_python/ab.py"
            file_path.parent.mkdir(parents=True)
            file_path.write_text("# module\n", encoding="utf-8")

            with patch("lib.workspace.get_source_directory", return_value=tmp_dir):
                resolver = WorkspacePathResolver("emu-main-next")
                resolved = resolver.find_file(
                    "hardware/google/aemu/tools/libs_python/ab.py"
                )

                self.assertIsNotNone(resolved)
                self.assertEqual(resolved, file_path)

    def test_find_directory_ancestor_fallback(self):
        """Tests fallback resolution walking up ancestor trees."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo_root = Path(tmp_dir) / "repo"
            sub_dir = repo_root / "nested/deep/child"
            target_dir = repo_root / "hardware/generic/tool"

            sub_dir.mkdir(parents=True)
            target_dir.mkdir(parents=True)

            resolver = WorkspacePathResolver(custom_roots=[sub_dir])
            resolved = resolver.find_directory("hardware/generic/tool")

            self.assertIsNotNone(resolved)
            self.assertEqual(resolved, target_dir)

    def test_find_tool_binary_bazel_bin(self):
        """Tests locating executable inside bazel-bin."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            bin_path = Path(tmp_dir) / "bazel-bin/tool/bin/my_tool"
            bin_path.parent.mkdir(parents=True)
            bin_path.write_text("#!/bin/sh\n", encoding="utf-8")
            bin_path.chmod(0o755)

            with patch("lib.workspace.get_source_directory", return_value=tmp_dir):
                resolver = WorkspacePathResolver("emu-main-next")
                resolved = resolver.find_tool_binary(
                    "my_tool", bazel_bin_rel="bazel-bin/tool/bin/my_tool"
                )

                self.assertIsNotNone(resolved)
                self.assertEqual(resolved, bin_path)

    def test_find_tool_binary_bazel_target_cquery(self):
        """Tests locating executable via BazelRunner cquery resolution."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            bin_path = Path(tmp_dir) / "bazel-out/k8-opt/bin/external/goldfish+/advisor"
            bin_path.parent.mkdir(parents=True)
            bin_path.write_text("#!/bin/sh\n", encoding="utf-8")
            bin_path.chmod(0o755)

            with patch(
                "lib.workspace.get_source_directory", return_value=tmp_dir
            ), patch("lib.bazel.BazelRunner.query_artifacts", return_value=[bin_path]):
                (Path(tmp_dir) / "WORKSPACE").write_text("", encoding="utf-8")
                resolver = WorkspacePathResolver(
                    "emu-main-next", custom_roots=[tmp_dir]
                )
                resolved = resolver.find_tool_binary(
                    "advisor",
                    bazel_target="@goldfish//emulator/crashreport/tool/advisor:advisor",
                )

                self.assertIsNotNone(resolved)
                self.assertEqual(resolved, bin_path)

    def test_find_tool_binary_glob_fallback(self):
        """Tests locating executable via resilient bazel-bin globbing."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            bin_path = Path(tmp_dir) / "bazel-bin/any_mangled_dir/advisor/advisor"
            bin_path.parent.mkdir(parents=True)
            bin_path.write_text("#!/bin/sh\n", encoding="utf-8")
            bin_path.chmod(0o755)

            resolver = WorkspacePathResolver(custom_roots=[tmp_dir])
            resolved = resolver.find_tool_binary("advisor")

            self.assertIsNotNone(resolved)
            self.assertEqual(resolved, bin_path)

    def test_find_non_existent(self):
        """Tests returning None when path cannot be resolved."""

        resolver = WorkspacePathResolver(custom_roots=[])
        self.assertIsNone(resolver.find_file("non/existent/file.txt"))
        self.assertIsNone(resolver.find_directory("non/existent/dir"))
        self.assertIsNone(resolver.find_tool_binary("non_existent_binary"))

    def test_resolve_bazel_target_subdirectory_convention_fallback(self):
        """Tests convention fallback resolves subdirectory Bazel target names."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            pkg_dir = root / "pkg"
            sub_target = pkg_dir / "sub" / "foo_test.py"
            sub_target.parent.mkdir(parents=True)
            sub_target.write_text("", encoding="utf-8")
            (pkg_dir / "command_test.py").write_text("", encoding="utf-8")
            (pkg_dir / "command_test.cpp").write_text("", encoding="utf-8")

            with patch(
                "lib.workspace.get_source_directory", return_value=None
            ), patch(
                "lib.workspace.get_all_source_directories", return_value=[]
            ):
                resolver = WorkspacePathResolver(custom_roots=[root])
                resolved_pkg, resolved_src = (
                    resolver.resolve_bazel_target_source_path(
                        "@aemu//pkg:sub/foo_test"
                    )
                )
            self.assertEqual(resolved_pkg, pkg_dir)
            self.assertEqual(resolved_src, sub_target)

    def test_find_tool_binary_windows_case_insensitive_bazel_bin(self):
        """Tests Windows tool lookup matches bazel-bin filenames case-insensitively."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            bazel_bin = Path(tmp_dir) / "bazel-bin"
            exe_path = bazel_bin / "pkg" / "Advisor.EXE"
            exe_path.parent.mkdir(parents=True)
            exe_path.write_text("", encoding="utf-8")

            resolver = WorkspacePathResolver(
                default_workspace="", custom_roots=[Path(tmp_dir)]
            )
            with patch.object(sys, "platform", "win32"):
                found = resolver.find_tool_binary("advisor")
            self.assertEqual(found, exe_path)

    def test_resolve_bazel_target_cquery_anchors_relative_path_and_falls_back(self):
        """Tests cquery anchors relative paths to root or execution_root and skips failing roots."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root1 = Path(tmp_dir) / "ws1"
            root2 = Path(tmp_dir) / "ws2"
            exec_root = Path(tmp_dir) / "exec_root"
            root1.mkdir()
            root2.mkdir()
            (root1 / "MODULE.bazel").write_text("", encoding="utf-8")
            (root2 / "WORKSPACE").write_text("", encoding="utf-8")
            src_file = root2 / "pkg" / "cquery_only_src.py"
            src_file.parent.mkdir(parents=True)
            src_file.write_text("", encoding="utf-8")
            ext_file = exec_root / "external" / "goldfish+" / "pkg" / "ext_only.cc"
            ext_file.parent.mkdir(parents=True)
            ext_file.write_text("", encoding="utf-8")

            queried_roots: list[Path] = []

            class _FakeRunner:
                def __init__(self, source_dir):
                    self.source_dir = Path(source_dir)

                def cquery(self, query_expr, *_args, **_kwargs):
                    queried_roots.append(self.source_dir)
                    if self.source_dir == root1:
                        raise RuntimeError("cquery failed on root1")
                    if "ext_target" in query_expr:
                        out = "external/goldfish+/pkg/ext_only.cc\n"
                    else:
                        out = "\npkg/cquery_only_src.py\n"
                    return type("Proc", (), {"returncode": 0, "stdout": out})()

                def get_info(self, key, cwd=None):
                    del cwd
                    return str(exec_root) if key == "execution_root" else None

            resolver = WorkspacePathResolver(
                default_workspace="", custom_roots=[root1, root2]
            )
            with patch("lib.workspace.BazelRunner", _FakeRunner), patch(
                "lib.workspace.get_all_source_directories", return_value=[]
            ):
                resolved_pkg, resolved_src = resolver.resolve_bazel_target_source_path(
                    "//pkg:foo_test"
                )
                ext_pkg, ext_src = resolver.resolve_bazel_target_source_path(
                    "@goldfish//pkg:ext_target"
                )
            self.assertEqual(queried_roots[:2], [root1, root2])
            self.assertEqual(resolved_pkg, src_file.parent)
            self.assertEqual(resolved_src, src_file)
            self.assertEqual(ext_pkg, ext_file.parent)
            self.assertEqual(ext_src, ext_file)

    def test_find_tool_binary_cquery_falls_back_across_workspace_roots(self):
        """Tests find_tool_binary falls back to a second Bazel root when the first fails."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root1 = Path(tmp_dir) / "ws1"
            root2 = Path(tmp_dir) / "ws2"
            root1.mkdir()
            root2.mkdir()
            (root1 / "WORKSPACE").write_text("", encoding="utf-8")
            (root2 / "MODULE.bazel").write_text("", encoding="utf-8")
            tool = root2 / "advisor"
            tool.write_text("#!/bin/sh\n", encoding="utf-8")
            tool.chmod(0o755)

            class _FakeRunner:
                def __init__(self, source_dir):
                    self.source_dir = Path(source_dir)

                def query_artifacts(self, *_args, **_kwargs):
                    if self.source_dir == root1:
                        raise RuntimeError("query failed on root1")
                    return [tool]

            resolver = WorkspacePathResolver(default_workspace="", custom_roots=[root1, root2])
            with patch("lib.workspace.BazelRunner", _FakeRunner):
                found = resolver.find_tool_binary("advisor", bazel_target="//pkg:advisor")
            self.assertEqual(found, tool)

    def test_resolve_bazel_target_build_ast_and_bzlmod_canonical_labels(self):
        """Tests BUILD AST rule scoping and Bzlmod @@// canonical target labels."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir(parents=True)
            other_py = pkg_dir / "other_test.py"
            other_py.write_text("", encoding="utf-8")
            foo_py = pkg_dir / "foo_test.py"
            foo_py.write_text("", encoding="utf-8")
            (pkg_dir / "BUILD.bazel").write_text(
                'alias(name = "foo_test", actual = ":impl")\n'
                'py_test(name = "other_test", srcs = ["other_test.py"])\n',
                encoding="utf-8",
            )

            resolver = WorkspacePathResolver(default_workspace="", custom_roots=[root])
            with patch("lib.workspace.get_all_source_directories", return_value=[]):
                resolved_pkg, resolved_src = resolver.resolve_bazel_target_source_path(
                    "@@//pkg:foo_test"
                )
                other_pkg, other_src = resolver.resolve_bazel_target_source_path(
                    "@@+ext+repo//pkg:other_test"
                )
            self.assertEqual(resolved_pkg, pkg_dir)
            self.assertEqual(resolved_src, foo_py)
            self.assertEqual(other_pkg, pkg_dir)
            self.assertEqual(other_src, other_py)

    def test_resolve_bazel_target_build_ast_select_concat_and_colon_labels(self):
        """Tests BUILD AST handles srcs concatenation, select(), :file labels, and Bzlmod ~."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            aemu_pkg = root / "hardware" / "google" / "aemu" / "pkg"
            aemu_pkg.mkdir(parents=True)
            sel_py = aemu_pkg / "selected_src.py"
            sel_py.write_text("", encoding="utf-8")
            (aemu_pkg / "BUILD.bazel").write_text(
                'py_test(\n'
                '    name = "combo_test",\n'
                '    srcs = ["//other:skip.py"] + select({\n'
                '        "//conditions:default": [":selected_src.py"],\n'
                '    }),\n'
                ')\n',
                encoding="utf-8",
            )
            qemu_pkg = root / "external" / "qemu" / "net"
            qemu_pkg.mkdir(parents=True)
            qemu_src = qemu_pkg / "net_test.cc"
            qemu_src.write_text("", encoding="utf-8")
            (qemu_pkg / "BUILD").write_text(
                'cc_test(\n'
                '    name = "net_test",\n'
                '    srcs = select({"//conditions:default": ["net_test.cc"]}),\n'
                ')\n',
                encoding="utf-8",
            )

            competing_pkg = root / "hardware" / "generic" / "goldfish" / "pkg"
            competing_pkg.mkdir(parents=True)
            (competing_pkg / "BUILD.bazel").write_text(
                'py_test(name = "combo_test", srcs = ["wrong.py"])\n',
                encoding="utf-8",
            )
            (competing_pkg / "wrong.py").write_text("", encoding="utf-8")

            resolver = WorkspacePathResolver(default_workspace="", custom_roots=[root])
            with patch("lib.workspace.get_all_source_directories", return_value=[]):
                for label in ("@@aemu~//pkg:combo_test", "@@aemu+1.0//pkg:combo_test"):
                    resolved_pkg, resolved_src = (
                        resolver.resolve_bazel_target_source_path(label)
                    )
                    self.assertEqual(resolved_pkg, aemu_pkg)
                    self.assertEqual(resolved_src, sel_py)

                q_pkg, q_src = resolver.resolve_bazel_target_source_path(
                    "@qemu//net:net_test"
                )
            self.assertEqual(q_pkg, qemu_pkg)
            self.assertEqual(q_src, qemu_src)

            self.assertEqual(
                parse_bazel_target_label("@@//pkg:foo_test"),
                ("//pkg:foo_test", (), "pkg", "foo_test"),
            )
            self.assertEqual(
                parse_bazel_target_label("@@aemu~//pkg:combo_test"),
                ("@aemu//pkg:combo_test", ("hardware/google/aemu",), "pkg", "combo_test"),
            )
            self.assertEqual(
                parse_bazel_target_label("@@aemu+1.0//pkg:combo_test"),
                ("@aemu//pkg:combo_test", ("hardware/google/aemu",), "pkg", "combo_test"),
            )
            self.assertEqual(
                parse_bazel_target_label("@@+ext+repo//pkg:other_test"),
                ("@@+ext+repo//pkg:other_test", (), "pkg", "other_test"),
            )
            for ext_label in (
                "@@_main~ext~repo//pkg:combo_test",
                "@@rules_python++pip+deps//pkg:combo_test",
            ):
                self.assertEqual(parse_bazel_target_label(ext_label)[0], ext_label)

    def test_release_dir_installed_candidates_and_ranked_bazel_bin_lookup(self):
        """Tests platform release dirs, installed binary candidates, and ranked lookup."""
        with patch.dict(os.environ, {"LOCALAPPDATA": "/win/local"}, clear=False):
            self.assertEqual(
                get_default_release_dir(is_windows=True),
                Path("/win/local") / "Google" / "EmuDevCLI",
            )
        with patch.object(Path, "home", return_value=Path("/home/tester")):
            self.assertEqual(
                get_default_release_dir(is_windows=False),
                Path("/home/tester") / ".android" / "emu-dev-cli",
            )
            posix_cands = _installed_binary_candidates("advisor", is_windows=False)
            self.assertEqual(len(posix_cands), 1)
            self.assertEqual(
                posix_cands[0],
                Path("/home/tester") / ".android" / "emu-dev-cli" / "lib" / "bin" / "advisor",
            )
            with patch.dict(os.environ, {"LOCALAPPDATA": "/win/local"}, clear=False):
                win_cands = _installed_binary_candidates("advisor.exe", is_windows=True)
                self.assertEqual(len(win_cands), 2)

        with tempfile.TemporaryDirectory() as tmp_dir:
            bazel_bin = Path(tmp_dir) / "bazel-bin"
            (bazel_bin / "sub").mkdir(parents=True)
            bare_bin = bazel_bin / "advisor"
            exe_bin = bazel_bin / "sub" / "ADVISOR.EXE"
            bare_bin.write_text("", encoding="utf-8")
            exe_bin.write_text("", encoding="utf-8")
            found = _find_binary_in_bazel_bin_dir(
                bazel_bin, ("advisor.exe", "advisor"), is_windows=True
            )
            self.assertEqual(found, exe_bin)

    def test_workspace_bazel_rejects_path_escape_and_tolerates_non_utf8_build(self):
        """Tests BUILD AST rejects path traversal/abs paths and falls back on invalid UTF-8."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            outside = root / "outside.py"
            outside.write_text("# outside\n", encoding="utf-8")
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            valid_src = pkg_dir / "safe_test.py"
            valid_src.write_text("# safe\n", encoding="utf-8")
            (pkg_dir / "BUILD.bazel").write_text(
                f'py_test(name = "escape", srcs = ["../outside.py", {str(outside)!r}, {f":{outside}"!r}])\n'
                f'py_test(name = "escape_then_safe", srcs = ["../outside.py", {str(outside)!r}, {f":{outside}"!r}, "safe_test.py"])\n',
                encoding="utf-8",
            )
            self.assertIsNone(find_target_src_in_build_file(pkg_dir, "escape"))
            self.assertEqual(
                find_target_src_in_build_file(pkg_dir, "escape_then_safe"),
                valid_src,
            )
            self.assertIsNone(find_target_src_by_convention(pkg_dir, "../outside"))
            self.assertIsNone(find_target_src_by_convention(pkg_dir, str(outside.with_suffix(""))))

            (pkg_dir / "BUILD.bazel").write_bytes(b"# \xff\xfe non-utf8\n")
            self.assertIsNone(find_target_src_in_build_file(pkg_dir, "safe_test"))
            self.assertEqual(find_target_src_by_convention(pkg_dir, "safe_test"), valid_src)

    def test_source_directory_atomic_save_backup_recovery_and_corrupt_protection(self):
        """Verifies `.bak` recovery and corrupt JSON protection."""
        from core.errors import ExecutionError
        from lib import source_config

        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "测试_🚀_é", "emu-dev-cli.json")
            saved = source_config.set_source_directory(
                "emu-main-next",
                os.path.join(tmp_dir, "work_测试_🚀_é"),
                config_path=cfg_path,
            )
            self.assertTrue(os.path.isfile(cfg_path))
            self.assertEqual(
                source_config.get_source_directory(
                    "emu-main-next", config_path=cfg_path
                ),
                saved,
            )

            source_config.set_source_directory(
                "emu-main-dev",
                os.path.join(tmp_dir, "dev_测试_🚀_é"),
                config_path=cfg_path,
            )
            self.assertTrue(os.path.isfile(f"{cfg_path}.bak"))

            Path(cfg_path).write_text("{corrupt json", encoding="utf-8")
            recovered = source_config.load_config(
                strict=True, config_path=cfg_path
            )
            self.assertEqual(
                recovered["source_directories"].get("emu-main-next"), saved
            )

            os.unlink(f"{cfg_path}.bak")
            source_config.ensure_codesearch_urls_config(config_path=cfg_path)
            self.assertEqual(
                Path(cfg_path).read_text(encoding="utf-8"), "{corrupt json"
            )
            with self.assertRaises(ExecutionError) as err_ctx:
                source_config.set_source_directory(
                    "git_main", tmp_dir, config_path=cfg_path
                )
            self.assertEqual(
                err_ctx.exception.error_code, "CORRUPT_CONFIG_FILE"
            )


if __name__ == "__main__":
    unittest.main()
