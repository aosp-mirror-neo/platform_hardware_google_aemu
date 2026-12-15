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
"""Unit tests for `plugin_bundle_installer`, `plugin_installer_config`, facade."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from dataclasses import replace
import json
import os
from pathlib import Path
import platform
import stat
import sys
import tempfile
import types
from typing import Any
import unittest

from commands.harness import constants as harness_constants
from commands.harness import plugin_installer as facade
from install import plugin_bundle as pb
from install import plugin_bundle_installer as pbi
from install import plugin_installer_config as pic
from install import pstack_skills_preference as psp
from install.installer import _load_fresh_plugin_installer_module
from lib.goldfish_libs_catalog import REUSABLE_LIBS_CATALOG
from testlib.plugin_bundle_fixtures import (
    build_minimal_cli_src,
    build_plugin_source_tree,
    build_standard_reconciliation_fixture,
    can_create_symlinks,
    capture_warnings_and_stdout,
    make_raising,
)

_UTF8_TAG: str = "测试_🚀_é"


@contextlib.contextmanager
def _swap_attr(obj: Any, name: str, value: Any) -> Iterator[None]:
    """Temporarily replaces `obj.<name>` and restores the original attribute."""
    missing = object()
    original = getattr(obj, name, missing)
    try:
        setattr(obj, name, value)
        yield
    finally:
        if original is missing:
            if hasattr(obj, name):
                delattr(obj, name)
        else:
            setattr(obj, name, original)


@contextlib.contextmanager
def _temp_home_and_cwd(home_dir: Path, cwd_dir: Path) -> Iterator[None]:
    """Temporarily sets process-global `HOME`, `USERPROFILE`, and `cwd`."""
    orig_cwd = os.getcwd()
    old_home = os.environ.get("HOME")
    old_userprofile = os.environ.get("USERPROFILE")
    home_dir.mkdir(parents=True, exist_ok=True)
    cwd_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.environ["HOME"] = str(home_dir)
        os.environ["USERPROFILE"] = str(home_dir)
        os.chdir(cwd_dir)
        yield
    finally:
        os.chdir(orig_cwd)
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
        if old_userprofile is None:
            os.environ.pop("USERPROFILE", None)
        else:
            os.environ["USERPROFILE"] = old_userprofile


@contextlib.contextmanager
def _temp_path_env(path_value: str) -> Iterator[None]:
    """Temporarily sets process-global `PATH` and restores it on exit."""
    old_path = os.environ.get("PATH")
    try:
        os.environ["PATH"] = path_value
        yield
    finally:
        if old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = old_path


def _make_stub_module_file(base: Path) -> Path:
    stub = base / "empty_rel" / "lib" / "install" / "pbi.py"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text("# stub\n", encoding="utf-8")
    return stub


class FacadeAndConstantsTest(unittest.TestCase):
    """Tests constant relocation and compatibility facade surface parity."""

    def test_plugin_dir_name_relocated_out_of_harness_constants(self) -> None:
        self.assertEqual(pbi.PLUGIN_DIR_NAME, "aemu-harness")
        self.assertFalse(hasattr(harness_constants, "PLUGIN_DIR_NAME"))

    def test_compatibility_facade_reexports_only_public_api(self) -> None:
        self.assertEqual(facade.__all__, pbi.__all__)
        for name in pbi.__all__:
            self.assertIs(getattr(facade, name), getattr(pbi, name), msg=name)
        self.assertFalse(hasattr(facade, "_load_plugin_bundle"))
        self.assertIn(pbi.SIDECAR_WEB_SECURITY_RELPATH,
                      pbi.REQUIRED_PLUGIN_FILES)

    def test_facade_evicts_stale_and_fails_closed_when_sibling_missing(
            self) -> None:
        install_pkg = sys.modules["install"]
        orig_path = list(install_pkg.__path__)
        saved_mod = sys.modules.get("install.plugin_bundle_installer")
        saved_attr = getattr(install_pkg, "plugin_bundle_installer", None)
        with tempfile.TemporaryDirectory() as tmp:
            fake_tree = Path(tmp) / "fake_tree"
            fake_install = fake_tree / "install"
            fake_install.mkdir(parents=True)
            fake_facade = (fake_tree / "commands" / "harness" /
                           "plugin_installer.py")
            fake_facade.parent.mkdir(parents=True)
            try:
                with _swap_attr(facade, "__file__", str(fake_facade)):
                    with self.assertRaises(ModuleNotFoundError):
                        facade._load_sibling_installer()
                    sys.modules.pop("install.plugin_bundle_installer", None)
                    setattr(install_pkg, "plugin_bundle_installer", saved_mod)
                    with self.assertRaises(ModuleNotFoundError):
                        facade._load_sibling_installer()
                    self.assertFalse(
                        hasattr(install_pkg, "plugin_bundle_installer"))
                self.assertEqual(list(install_pkg.__path__), orig_path)
            finally:
                if saved_mod is not None:
                    sys.modules["install.plugin_bundle_installer"] = saved_mod
                if saved_attr is not None:
                    setattr(install_pkg, "plugin_bundle_installer", saved_attr)
                install_pkg.__path__[:] = orig_path

    def test_facade_cold_load_via_stub_and_wrong_tree_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tree_b = root / "tree_b"
            inst_b = tree_b / "install"
            inst_b.mkdir(parents=True)
            (inst_b / "plugin_bundle_installer.py").write_text(
                "MARKER = 'facade_b'\n", encoding="utf-8")
            facade_b = tree_b / "commands" / "harness" / "plugin_installer.py"
            facade_b.parent.mkdir(parents=True)

            saved_install = sys.modules.get("install")
            saved_pbi = sys.modules.get("install.plugin_bundle_installer")
            try:
                sys.modules.pop("install", None)
                sys.modules.pop("install.plugin_bundle_installer", None)
                with _swap_attr(facade, "__file__", str(facade_b)):
                    loaded = facade._load_sibling_installer()
                    self.assertEqual(loaded.MARKER, "facade_b")
                    self.assertNotIn("install", sys.modules)
                    self.assertNotIn("install.plugin_bundle_installer",
                                     sys.modules)

                sys.modules["install"] = None  # type: ignore[assignment]
                with _swap_attr(facade, "__file__", str(facade_b)):
                    with self.assertRaises(ModuleNotFoundError):
                        facade._load_sibling_installer()
                self.assertIsNone(sys.modules["install"])
            finally:
                sys.modules.pop("install", None)
                sys.modules.pop("install.plugin_bundle_installer", None)
                if saved_install is not None:
                    sys.modules["install"] = saved_install
                if saved_pbi is not None:
                    sys.modules["install.plugin_bundle_installer"] = saved_pbi

    def test_facade_cold_load_import_error_retries_stub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_src = root / "empty_src"
            (empty_src / "install").mkdir(parents=True)
            (empty_src / "install" / "__init__.py").write_text("",
                                                               encoding="utf-8")
            inst_b = root / "tree_b" / "install"
            inst_b.mkdir(parents=True)
            (inst_b / "plugin_bundle_installer.py").write_text(
                "MARKER = 'stub_retry'\n", encoding="utf-8")
            facade_b = (root / "tree_b" / "commands" / "harness" /
                        "plugin_installer.py")
            facade_b.parent.mkdir(parents=True)
            saved_path = list(sys.path)
            saved_install = sys.modules.pop("install", None)
            saved_pbi = sys.modules.pop("install.plugin_bundle_installer", None)
            try:
                sys.path[:] = [str(empty_src)]
                with _swap_attr(facade, "__file__", str(facade_b)):
                    loaded = facade._load_sibling_installer()
                    self.assertEqual(loaded.MARKER, "stub_retry")
                    self.assertNotIn("install", sys.modules)
            finally:
                sys.path[:] = saved_path
                sys.modules.pop("install", None)
                sys.modules.pop("install.plugin_bundle_installer", None)
                if saved_install is not None:
                    sys.modules["install"] = saved_install
                if saved_pbi is not None:
                    sys.modules["install.plugin_bundle_installer"] = saved_pbi

    def test_facade_warm_load_handles_symlinked_install_dir(self) -> None:
        if not can_create_symlinks():
            self.skipTest("Symlinks unavailable on this platform")
        install_pkg = sys.modules["install"]
        orig_path = list(install_pkg.__path__)
        saved_mod = sys.modules.get("install.plugin_bundle_installer")
        saved_attr = getattr(install_pkg, "plugin_bundle_installer", None)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_install = base / "real_install"
            real_install.mkdir(parents=True)
            (real_install / "plugin_bundle_installer.py").write_text(
                "MARKER = 'symlink_warm'\n", encoding="utf-8")
            fake_tree = base / "fake_tree"
            fake_facade = (fake_tree / "commands" / "harness" /
                           "plugin_installer.py")
            fake_facade.parent.mkdir(parents=True)
            os.symlink(real_install, fake_tree / "install")
            try:
                with _swap_attr(facade, "__file__", str(fake_facade)):
                    loaded = facade._load_sibling_installer()
                    self.assertEqual(loaded.MARKER, "symlink_warm")
                    cached = facade._load_sibling_installer()
                    self.assertIs(cached, loaded)
                self.assertEqual(list(install_pkg.__path__), orig_path)
            finally:
                sys.modules.pop("install.plugin_bundle_installer", None)
                if saved_mod is not None:
                    sys.modules["install.plugin_bundle_installer"] = saved_mod
                if saved_attr is not None:
                    setattr(install_pkg, "plugin_bundle_installer", saved_attr)
                elif hasattr(install_pkg, "plugin_bundle_installer"):
                    delattr(install_pkg, "plugin_bundle_installer")
                install_pkg.__path__[:] = orig_path


class DefaultDestAndExplicitSourceDiscoveryTest(unittest.TestCase):
    """Tests default destination paths and explicit source directory lookup."""

    def test_get_default_plugin_dest_dir_scopes_and_unicode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            global_dir = pbi.get_default_plugin_dest_dir(home_dir=base)
            self.assertEqual(
                global_dir,
                base / ".gemini" / "config" / "plugins" / "aemu-harness",
            )
            ws_dir = pbi.get_default_plugin_dest_dir(
                scope=" WORKSPACE ",
                workspace_dir=base / "ws",
            )
            self.assertEqual(
                ws_dir,
                base / "ws" / ".agent" / "plugins" / "aemu-harness",
            )
            self.assertEqual(
                pbi.get_default_plugin_dest_dir(home_dir=base, scope=""),
                global_dir,
            )
            with _temp_home_and_cwd(base / "h", base / "c"):
                self.assertEqual(
                    pbi.get_default_plugin_dest_dir().resolve(),
                    (base / "h" / ".gemini" / "config" / "plugins" /
                     "aemu-harness").resolve(),
                )
                self.assertEqual(
                    pbi.get_default_plugin_dest_dir(
                        scope="workspace").resolve(),
                    (base / "c" / ".agent" / "plugins" /
                     "aemu-harness").resolve(),
                )

    def test_resolve_explicit_source_dir_layouts(self) -> None:
        self.assertIsNone(pbi.resolve_bundled_plugin_source_dir(""))
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            base.mkdir()
            self.assertIsNone(pbi.resolve_bundled_plugin_source_dir(base))

            layouts = (
                ("aemu_tree",
                 Path("hardware/google/aemu/tools/emu-dev-cli/harness/plugin")),
                ("tools_tree", Path("tools/emu-dev-cli/harness/plugin")),
                ("harness_tree", Path("harness/plugin")),
                ("direct", Path(".")),
            )
            for label, rel in layouts:
                with self.subTest(layout=label):
                    root = base / label
                    target = root if rel == Path(".") else root / rel
                    target.mkdir(parents=True, exist_ok=True)
                    (target / "plugin.json").write_text("{}", encoding="utf-8")
                    self.assertEqual(
                        pbi.resolve_bundled_plugin_source_dir(root), target)

    def test_resolve_explicit_source_dir_accepts_non_file_plugin_json(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            dir_pj = base / "dir_pj"
            (dir_pj / "plugin.json").mkdir(parents=True)
            self.assertEqual(pbi.resolve_bundled_plugin_source_dir(dir_pj),
                             dir_pj)

            if can_create_symlinks():
                sym_root = base / "sym_pj"
                sym_root.mkdir()
                os.symlink(base / "missing.json", sym_root / "plugin.json")
                self.assertEqual(
                    pbi.resolve_bundled_plugin_source_dir(sym_root), sym_root)


class AutoDiscoverySourceDirTest(unittest.TestCase):
    """Focused tests for `resolve_bundled_plugin_source_dir(None)` fallbacks."""

    def test_auto_discovery_finds_release_layout_from_module_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            stub = _make_stub_module_file(base)
            rel_plugin = base / "empty_rel" / "lib" / "harness" / "plugin"
            rel_plugin.mkdir(parents=True)
            (rel_plugin / "plugin.json").write_text("{}", encoding="utf-8")
            with _temp_home_and_cwd(base / "home", base / "cwd"), _swap_attr(
                    pbi, "__file__", str(stub)):
                resolved = pbi.resolve_bundled_plugin_source_dir()
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved.resolve(), rel_plugin.resolve())

    def test_auto_discovery_walks_up_from_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            stub = _make_stub_module_file(base)
            cwd_root = base / "cwd"
            cwd_plugin = cwd_root / "harness" / "plugin"
            cwd_plugin.mkdir(parents=True)
            (cwd_plugin / "plugin.json").write_text("{}", encoding="utf-8")
            with _temp_home_and_cwd(base / "home",
                                    cwd_root / "sub" / "deep"), _swap_attr(
                                        pbi, "__file__", str(stub)):
                resolved = pbi.resolve_bundled_plugin_source_dir()
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved.resolve(), cwd_plugin.resolve())

    def test_auto_discovery_uses_branch_source_dir_and_survives_errors(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            stub = _make_stub_module_file(base)
            ws_dir = base / "cfg_ws"
            ws_plugin = ws_dir / "tools" / "emu-dev-cli" / "harness" / "plugin"
            ws_plugin.mkdir(parents=True)
            (ws_plugin / "plugin.json").write_text("{}", encoding="utf-8")

            def _fake_get_src(branch: str) -> str | None:
                if branch == "emu-main-next":
                    raise RuntimeError("corrupt source registry")
                return str(ws_dir) if branch == "emu-main-dev" else None

            with _temp_home_and_cwd(base / "home", base / "cwd"), _swap_attr(
                    pbi, "__file__",
                    str(stub)), _swap_attr(pbi, "get_source_directory",
                                           _fake_get_src), _swap_attr(
                                               pbi,
                                               "get_all_source_directories",
                                               lambda: []):
                self.assertEqual(pbi.resolve_bundled_plugin_source_dir(),
                                 ws_plugin)

    def test_auto_discovery_checks_all_source_directories_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            stub = _make_stub_module_file(base)
            all_ws = base / "all_ws"
            all_plugin = all_ws / "harness" / "plugin"
            all_plugin.mkdir(parents=True)
            (all_plugin / "plugin.json").write_text("{}", encoding="utf-8")
            entries = [123, {"path": ""}, {"path": str(all_ws)}]
            with _temp_home_and_cwd(base / "home", base / "cwd"), _swap_attr(
                    pbi, "__file__",
                    str(stub)), _swap_attr(pbi, "get_source_directory",
                                           lambda _b: None), _swap_attr(
                                               pbi,
                                               "get_all_source_directories",
                                               lambda: entries):
                self.assertEqual(pbi.resolve_bundled_plugin_source_dir(),
                                 all_plugin)

    def test_auto_discovery_returns_none_when_cwd_and_registry_fail(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            stub = _make_stub_module_file(base)
            found = pic.find_bundled_plugin_source_dir(
                None,
                module_file=stub.resolve(),
                home_dir=base / "home",
                cwd_fn=make_raising(OSError("cwd deleted")),
                get_source_dir_fn=lambda _b: None,
                get_all_source_dirs_fn=make_raising(RuntimeError("failed")),
            )
            self.assertIsNone(found)


class CliCommandDiscoveryTest(unittest.TestCase):
    """Tests `resolve_emu_dev_cli_command` using real temp PATH/home entries."""

    def test_prefers_executable_found_on_path(self) -> None:
        if platform.system().lower() == "windows":
            self.skipTest("POSIX executable bit check")
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / _UTF8_TAG / "bin"
            bin_dir.mkdir(parents=True)
            cli_bin = bin_dir / "emu-dev-cli"
            cli_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            cli_bin.chmod(0o755)
            with _temp_path_env(str(bin_dir)):
                self.assertEqual(
                    Path(pbi.resolve_emu_dev_cli_command()).resolve(),
                    cli_bin.resolve(),
                )

    def test_home_candidate_requires_exec_bit_then_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            home_dir = base / "home"
            fake_src = base / "pkg" / "src"
            fake_mod = fake_src / "install" / "plugin_bundle_installer.py"
            fake_mod.parent.mkdir(parents=True)
            fake_mod.write_text("# stub\n", encoding="utf-8")
            empty_path_dir = base / "empty_path"
            empty_path_dir.mkdir()

            cand = home_dir / ".android" / "bin" / "emu-dev-cli"
            cand.parent.mkdir(parents=True)
            cand.write_text("#!/bin/sh\n", encoding="utf-8")
            is_posix = platform.system().lower() != "windows"
            if is_posix:
                cand.chmod(0o644)

            with _temp_home_and_cwd(home_dir, base / "cwd"), _temp_path_env(
                    str(empty_path_dir)), _swap_attr(pbi, "__file__",
                                                     str(fake_mod)):
                if is_posix:
                    self.assertEqual(pbi.resolve_emu_dev_cli_command(),
                                     "emu-dev-cli")
                    cand.chmod(0o755)
                self.assertEqual(
                    Path(pbi.resolve_emu_dev_cli_command()).resolve(),
                    cand.resolve(),
                )

                cand.unlink()
                main_py = fake_src / "__main__.py"
                main_py.write_text("pass\n", encoding="utf-8")
                self.assertEqual(
                    pbi.resolve_emu_dev_cli_command(),
                    f"{sys.executable} {main_py.resolve()}",
                )

                main_py.unlink()
                self.assertEqual(pbi.resolve_emu_dev_cli_command(),
                                 "emu-dev-cli")


class SiblingBundleLoaderUnitTest(unittest.TestCase):
    """Tests `_is_plugin_bundle_module`, eviction, and fail-closed loading."""

    def test_is_plugin_bundle_module_excludes_installer_itself(self) -> None:
        self.assertFalse(
            pbi._is_plugin_bundle_module("install.plugin_bundle_installer"))
        self.assertTrue(pbi._is_plugin_bundle_module("install.plugin_bundle"))
        self.assertTrue(
            pbi._is_plugin_bundle_module("install.plugin_bundle_stamp"))
        self.assertTrue(
            pbi._is_plugin_bundle_module("install.plugin_installer_config"))
        self.assertFalse(pbi._is_plugin_bundle_module("install.installer"))
        self.assertFalse(pbi._is_plugin_bundle_module("commands.harness"))

    def test_evict_mismatched_bundle_modules_even_when_missing_in_sibling(
            self) -> None:
        saved_mods = {
            k: sys.modules[k]
            for k in list(sys.modules)
            if pbi._is_plugin_bundle_module(k)
        }
        with tempfile.TemporaryDirectory() as tmp:
            sibling_dir = Path(tmp) / "install_new"
            sibling_dir.mkdir()
            other_file = Path(tmp) / "other" / "plugin_bundle_deleted.py"
            other_file.parent.mkdir()
            other_file.write_text("X = 2\n", encoding="utf-8")

            orphan_file = Path(tmp) / "other" / "plugin_bundle_orphan.py"
            orphan_mod = types.ModuleType("install.plugin_bundle_orphan")
            orphan_mod.__file__ = str(orphan_file)

            fake_pkg = types.ModuleType("install_fake")
            stale_mod = types.ModuleType("install.plugin_bundle_deleted")
            stale_mod.__file__ = str(other_file)
            setattr(fake_pkg, "plugin_bundle_deleted", stale_mod)
            setattr(fake_pkg, "plugin_bundle_orphan", orphan_mod)

            key_stale = "install.plugin_bundle_deleted"
            key_standin = "install.plugin_bundle_standin"
            key_none = "install.plugin_bundle_blocked"
            try:
                for k in list(saved_mods):
                    sys.modules.pop(k, None)
                sys.modules[key_stale] = stale_mod
                sys.modules[
                    key_standin] = types.SimpleNamespace(  # type: ignore[assignment]
                    )
                sys.modules[key_none] = None  # type: ignore[assignment]
                evicted = pbi._evict_mismatched_bundle_modules(
                    sibling_dir, fake_pkg)
                self.assertEqual(
                    evicted,
                    [key_stale, "install.plugin_bundle_orphan"],
                )
                self.assertNotIn(key_stale, sys.modules)
                self.assertFalse(hasattr(fake_pkg, "plugin_bundle_deleted"))
                self.assertFalse(hasattr(fake_pkg, "plugin_bundle_orphan"))
                self.assertIn(key_standin, sys.modules)
                self.assertIn(key_none, sys.modules)
                self.assertIsNone(sys.modules[key_none])
            finally:
                for key in (key_stale, key_standin, key_none):
                    sys.modules.pop(key, None)
                sys.modules.update(saved_mods)

    def test_clear_bundle_modules_preserves_keep_and_none_sentinels(
            self) -> None:
        saved_mods = {
            k: sys.modules[k]
            for k in list(sys.modules)
            if k == "install" or pbi._is_plugin_bundle_module(k)
        }
        key_keep = "install.plugin_bundle_keep"
        key_none = "install.plugin_bundle_halted"
        sys.modules[key_keep] = types.ModuleType(key_keep)
        sys.modules[key_none] = None  # type: ignore[assignment]
        try:
            pbi._clear_bundle_modules(keep={key_keep})
            self.assertIn(key_keep, sys.modules)
            self.assertIn(key_none, sys.modules)
            self.assertIsNone(sys.modules[key_none])
            self.assertNotIn("install", sys.modules)
        finally:
            for key in (key_keep, key_none):
                sys.modules.pop(key, None)
            sys.modules.update(saved_mods)

    def test_load_sibling_module_reraises_when_sibling_dir_missing(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "no_such_dir"
            with _swap_attr(pbi, "_SIBLING_DIR", missing_dir):
                with self.assertRaisesRegex(ImportError, "missing"):
                    pbi._load_sibling_module(
                        "plugin_bundle",
                        make_raising(ImportError("missing")),
                    )

    def test_warm_load_fails_closed_when_module_or_submodule_leaks(
            self) -> None:
        install_pkg = sys.modules["install"]
        orig_path = list(install_pkg.__path__)
        saved_mods = {
            k: sys.modules[k]
            for k in list(sys.modules)
            if pbi._is_plugin_bundle_module(k)
        }
        saved_attrs = {
            a: getattr(install_pkg, a)
            for a in list(vars(install_pkg))
            if pbi._is_plugin_bundle_module(f"install.{a}")
        }
        with tempfile.TemporaryDirectory() as tmp:
            empty_sibling = Path(tmp) / "empty_install"
            empty_sibling.mkdir()
            other_dir = Path(tmp) / "old_tree"
            other_dir.mkdir()
            leaked_mod = types.ModuleType("install.plugin_bundle_leaked")
            leaked_mod.__file__ = str(other_dir / "plugin_bundle_leaked.py")
            tainted_mod = types.ModuleType("install.plugin_bundle_parent")
            tainted_mod.__file__ = str(empty_sibling /
                                       "plugin_bundle_parent.py")

            def _return_tainted_with_leak() -> types.ModuleType:
                sys.modules["install.plugin_bundle_parent"] = tainted_mod
                setattr(install_pkg, "plugin_bundle_parent", tainted_mod)
                sys.modules["install.plugin_bundle_leaked"] = leaked_mod
                return tainted_mod

            try:
                with _swap_attr(pbi, "_SIBLING_DIR", empty_sibling):
                    with self.assertRaisesRegex(
                            ModuleNotFoundError,
                            r"install\.plugin_bundle_leaked"):
                        pbi._load_sibling_module("plugin_bundle_parent",
                                                 _return_tainted_with_leak)
                self.assertNotIn("install.plugin_bundle_leaked", sys.modules)
                self.assertNotIn("install.plugin_bundle_parent", sys.modules)
                self.assertFalse(hasattr(install_pkg, "plugin_bundle_parent"))
                self.assertEqual(list(install_pkg.__path__), orig_path)
            finally:
                for key in (
                        "install.plugin_bundle_leaked",
                        "install.plugin_bundle_parent",
                ):
                    sys.modules.pop(key, None)
                if hasattr(install_pkg, "plugin_bundle_parent"):
                    delattr(install_pkg, "plugin_bundle_parent")
                sys.modules.update(saved_mods)
                for attr, val in saved_attrs.items():
                    setattr(install_pkg, attr, val)
                install_pkg.__path__[:] = orig_path

    def test_warm_load_prefers_sibling_and_restores_pkg_path(self) -> None:
        install_pkg = sys.modules["install"]
        orig_path = list(install_pkg.__path__)
        saved_mods = {
            k: sys.modules[k]
            for k in list(sys.modules)
            if pbi._is_plugin_bundle_module(k)
        }
        saved_attrs = {
            a: getattr(install_pkg, a)
            for a in list(vars(install_pkg))
            if pbi._is_plugin_bundle_module(f"install.{a}")
        }
        with tempfile.TemporaryDirectory() as tmp:
            pkg_dir = Path(tmp) / "alt_install"
            pkg_dir.mkdir()
            (pkg_dir / "plugin_installer_config.py").write_text(
                "MARKER = 'alt'\n", encoding="utf-8")
            try:
                with _swap_attr(pbi, "_SIBLING_DIR", pkg_dir):
                    loaded = pbi._load_installer_config()
                    self.assertEqual(loaded.MARKER, "alt")
                self.assertEqual(list(install_pkg.__path__), orig_path)
            finally:
                for k in list(sys.modules):
                    if pbi._is_plugin_bundle_module(k):
                        sys.modules.pop(k, None)
                sys.modules.update(saved_mods)
                for attr in list(vars(install_pkg)):
                    if pbi._is_plugin_bundle_module(f"install.{attr}"):
                        delattr(install_pkg, attr)
                for attr, val in saved_attrs.items():
                    setattr(install_pkg, attr, val)
                install_pkg.__path__[:] = orig_path

    def test_cold_load_stub_retries_on_wrong_tree_and_import_error(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            stub_dir = base / "tree_b"
            stub_dir.mkdir()
            (stub_dir / "plugin_bundle_probe.py").write_text("TAG = 'stub_b'\n",
                                                             encoding="utf-8")
            wrong_mod = types.ModuleType("install.plugin_bundle_probe")
            wrong_mod.__file__ = str(base / "tree_a" / "plugin_bundle_probe.py")
            saved_all = {
                k: sys.modules[k]
                for k in list(sys.modules)
                if k == "install" or pbi._is_plugin_bundle_module(k)
            }
            try:
                for k in list(saved_all):
                    sys.modules.pop(k, None)
                calls = [0]

                def _wrong_then_stub() -> types.ModuleType:
                    calls[0] += 1
                    if calls[0] == 1:
                        return wrong_mod
                    from install import plugin_bundle_probe  # type: ignore
                    return plugin_bundle_probe

                with _swap_attr(pbi, "_SIBLING_DIR", stub_dir):
                    mod_retry = pbi._load_sibling_module(
                        "plugin_bundle_probe", _wrong_then_stub)
                    self.assertEqual(mod_retry.TAG, "stub_b")
                    self.assertNotIn("install", sys.modules)

                    err_calls = [0]

                    def _err_then_stub() -> types.ModuleType:
                        err_calls[0] += 1
                        if err_calls[0] == 1:
                            raise ImportError("missing in old tree")
                        from install import plugin_bundle_probe  # type: ignore
                        return plugin_bundle_probe

                    mod_err = pbi._load_sibling_module("plugin_bundle_probe",
                                                       _err_then_stub)
                    self.assertEqual(mod_err.TAG, "stub_b")
                    self.assertNotIn("install", sys.modules)
            finally:
                for k in list(sys.modules):
                    if k == "install" or pbi._is_plugin_bundle_module(k):
                        sys.modules.pop(k, None)
                sys.modules.update(saved_all)


class FallbackSchemaAndConfigRegistrationTest(unittest.TestCase):
    """Focused tests for fallback report dicts and `config.json` editing."""

    def test_make_fallback_install_report_and_status_schemas(self) -> None:
        rep_auto = pbi._make_fallback_install_report("/tmp/p", "cli", None,
                                                     "err")
        self.assertFalse(rep_auto["installed"])
        self.assertEqual(rep_auto["error"], "err")
        self.assertEqual(rep_auto["pstack_skills"]["requested_mode"], "auto")
        self.assertEqual(rep_auto["pstack_skills"]["problems"], [])

        extra = {"code": "install_exception", "path": "/tmp/p", "detail": "x"}
        rep_omit = pbi._make_fallback_install_report("/tmp/p", "cli", "omit",
                                                     "err2", extra)
        self.assertEqual(rep_omit["pstack_skills"]["requested_mode"], "omit")
        self.assertEqual(rep_omit["pstack_skills"]["problems"], [extra])

        status = pbi._make_fallback_status("/tmp/p", "cli",
                                           "plugin_bundle_unavailable", "boom")
        self.assertFalse(status["installed"])
        self.assertEqual(status["refresh_due"], "unknown")
        self.assertEqual(status["refresh_reason"], "plugin_bundle_unavailable")
        self.assertEqual(status["missing_files"],
                         list(pbi.REQUIRED_PLUGIN_FILES))
        self.assertEqual(status["problems"][0]["detail"], "boom")

    def test_enable_config_skips_non_plugins_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            other_dest = base / "custom" / "aemu-harness"
            other_dest.mkdir(parents=True)
            pic.enable_plugin_and_sidecar_in_config(other_dest, pb.DEFAULT_FS,
                                                    pbi.PLUGIN_DIR_NAME)
            self.assertFalse((base / "config.json").exists())

    def test_enable_config_creates_and_preserves_existing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / _UTF8_TAG / "cfg"
            dest = cfg_dir / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            config_json = cfg_dir / "config.json"

            pic.enable_plugin_and_sidecar_in_config(dest, pb.DEFAULT_FS,
                                                    pbi.PLUGIN_DIR_NAME)
            created = json.loads(config_json.read_text(encoding="utf-8"))
            self.assertTrue(created["plugins"]["aemu-harness"]["enabled"])
            self.assertTrue(
                created["sidecars"]["aemu-harness/aemu_harness_ui"]["enabled"])
            self.assertTrue(
                created["sidecars"]["aemu-harness/aemu_gerrit_ui"]["enabled"])

            config_json.write_text(
                json.dumps({
                    "other": _UTF8_TAG,
                    "plugins": {
                        "x": {}
                    }
                }),
                encoding="utf-8",
            )
            pic.enable_plugin_and_sidecar_in_config(dest, pb.DEFAULT_FS,
                                                    pbi.PLUGIN_DIR_NAME)
            preserved = json.loads(config_json.read_text(encoding="utf-8"))
            self.assertEqual(preserved["other"], _UTF8_TAG)
            self.assertIn("x", preserved["plugins"])
            self.assertTrue(preserved["plugins"]["aemu-harness"]["enabled"])

    def test_enable_config_handles_empty_nondict_and_partial_entries(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / _UTF8_TAG / "cfg"
            dest = cfg_dir / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            config_json = cfg_dir / "config.json"

            config_json.write_text("   \n", encoding="utf-8")
            pic.enable_plugin_and_sidecar_in_config(dest, pb.DEFAULT_FS,
                                                    pbi.PLUGIN_DIR_NAME)
            self.assertTrue(
                json.loads(config_json.read_text(
                    encoding="utf-8"))["plugins"]["aemu-harness"]["enabled"])

            config_json.write_text("[1, 2, 3]\n", encoding="utf-8")
            pic.enable_plugin_and_sidecar_in_config(dest, pb.DEFAULT_FS,
                                                    pbi.PLUGIN_DIR_NAME)
            self.assertEqual(config_json.read_text(encoding="utf-8"),
                             "[1, 2, 3]\n")

            config_json.write_text(
                json.dumps({
                    "plugins": "not-a-dict",
                    "sidecars": {
                        "aemu-harness/aemu_harness_ui": "bad"
                    },
                }),
                encoding="utf-8",
            )
            pic.enable_plugin_and_sidecar_in_config(dest, pb.DEFAULT_FS,
                                                    pbi.PLUGIN_DIR_NAME)
            partial = json.loads(config_json.read_text(encoding="utf-8"))
            self.assertEqual(partial["plugins"], "not-a-dict")
            self.assertEqual(
                partial["sidecars"]["aemu-harness/aemu_harness_ui"], "bad")
            self.assertTrue(
                partial["sidecars"]["aemu-harness/aemu_gerrit_ui"]["enabled"])

    def test_enable_config_swallows_corrupt_json_and_io_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / _UTF8_TAG / "cfg"
            dest = cfg_dir / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            config_json = cfg_dir / "config.json"
            config_json.write_text("{corrupt", encoding="utf-8")

            pic.enable_plugin_and_sidecar_in_config(dest, pb.DEFAULT_FS,
                                                    pbi.PLUGIN_DIR_NAME)
            self.assertEqual(config_json.read_text(encoding="utf-8"),
                             "{corrupt")

            ro_fs = replace(
                pb.DEFAULT_FS,
                read_bytes=make_raising(IsADirectoryError("is a dir")),
                write_text=make_raising(OSError("read-only")),
            )
            pic.enable_plugin_and_sidecar_in_config(dest, ro_fs,
                                                    pbi.PLUGIN_DIR_NAME)


class InstallAndRewriteTest(unittest.TestCase):
    """Focused end-to-end tests for installation, rendering, and stamps."""

    def test_install_rewrites_hooks_mcp_sidecars_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            src = build_standard_reconciliation_fixture(base / "src_plugin",
                                                        include_unlisted=False)
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "gemini_cfg" / "plugins" / "aemu-harness"
            cli_cmd = f"/opt/{_UTF8_TAG}/emu-dev-cli"

            rep = pbi.install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command=cli_cmd,
                cli_src_dir=cli_src,
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            self.assertEqual(rep["plugin_dir"], str(dest))
            self.assertEqual(rep["cli_command"], cli_cmd)

            hooks_data = json.loads(
                (dest / "hooks.json").read_text(encoding="utf-8"))
            hook_cmd = (hooks_data["aemu-harness"]["PreToolUse"][0]["hooks"][0]
                        ["command"])
            self.assertNotIn("__EMU_DEV_CLI_BIN__", hook_cmd)
            self.assertIn(_UTF8_TAG, hook_cmd)

            mcp_data = json.loads(
                (dest / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(
                mcp_data["mcpServers"]["aemu-harness-mcp"]["command"], cli_cmd)

            for sidecar in ("aemu_harness_ui", "aemu_gerrit_ui"):
                srv = dest / "sidecars" / sidecar / "server.py"
                self.assertIn(_UTF8_TAG, srv.read_text(encoding="utf-8"))
                self.assertNotIn("__EMU_DEV_CLI_SRC_DIR__",
                                 srv.read_text(encoding="utf-8"))
                if platform.system().lower() != "windows":
                    self.assertEqual(
                        stat.S_IMODE(srv.stat().st_mode) & 0o111, 0o111)

            catalog_json = json.loads(
                (dest /
                 pbi.SIDECAR_LIBS_CATALOG_RELPATH).read_text(encoding="utf-8"))
            self.assertEqual(len(catalog_json), len(REUSABLE_LIBS_CATALOG))
            self.assertEqual(
                (dest / pbi.SIDECAR_WEB_SECURITY_RELPATH).read_bytes(),
                (cli_src / "core" / "web" / "security.py").read_bytes(),
            )
            cfg = json.loads((base / "gemini_cfg" /
                              "config.json").read_text(encoding="utf-8"))
            self.assertTrue(cfg["plugins"]["aemu-harness"]["enabled"])

    def test_install_splits_multi_token_cli_command_in_mcp_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            src = build_standard_reconciliation_fixture(base / "src_plugin",
                                                        include_unlisted=False)
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "gemini_py" / "plugins" / "aemu-harness"
            py_cmd = f"python3 /opt/{_UTF8_TAG}/__main__.py"
            rep = pbi.install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command=py_cmd,
                cli_src_dir=cli_src,
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            mcp_py = json.loads(
                (dest / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(
                mcp_py["mcpServers"]["aemu-harness-mcp"]["command"], "python3")
            self.assertEqual(
                mcp_py["mcpServers"]["aemu-harness-mcp"]["args"],
                [f"/opt/{_UTF8_TAG}/__main__.py", "harness", "mcp-server"],
            )

    def test_status_detects_missing_fresh_and_drifted_stamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            src = build_standard_reconciliation_fixture(base / "src_plugin",
                                                        include_unlisted=False)
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "gemini_cfg" / "plugins" / "aemu-harness"

            st_missing = pbi.get_harness_plugin_status(target_dir=dest,
                                                       source_plugin_dir=src,
                                                       cli_src_dir=cli_src)
            self.assertFalse(st_missing["installed"])
            self.assertEqual(st_missing["refresh_due"], pb.REFRESH_DUE)

            rep = pbi.install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            pj = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
            parsed = pb.parse_plugin_install_stamp(pj["version"])
            self.assertEqual(parsed.kind, "current")
            self.assertEqual(parsed.effective_mode, "bundle")

            st_ok = pbi.get_harness_plugin_status(target_dir=dest,
                                                  source_plugin_dir=src,
                                                  cli_src_dir=cli_src)
            self.assertTrue(st_ok["installed"])
            self.assertEqual(st_ok["refresh_due"], pb.REFRESH_NOT_DUE)
            self.assertEqual(st_ok["installed_version"],
                             st_ok["expected_version"])

            sec = cli_src / "core" / "web" / "security.py"
            sec.write_text("# modified\nALLOWED = False\n", encoding="utf-8")
            st_drift = pbi.get_harness_plugin_status(target_dir=dest,
                                                     source_plugin_dir=src,
                                                     cli_src_dir=cli_src)
            self.assertEqual(st_drift["refresh_due"], pb.REFRESH_DUE)
            self.assertNotEqual(st_drift["installed_version"],
                                st_drift["expected_version"])

    def test_default_targets_and_workspace_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_umask = os.umask(0o002)
            try:
                base = Path(tmp) / _UTF8_TAG
                home_dir = base / "home"
                ws_dir = base / "ws"
                src = build_plugin_source_tree(base / "src_plugin")
                with _temp_home_and_cwd(home_dir, ws_dir):
                    rep_ws = pbi.install_harness_plugin(
                        source_plugin_dir=src,
                        scope="workspace",
                        workspace_dir=ws_dir,
                        cli_command="emu-dev-cli",
                    )
                    self.assertTrue(rep_ws["installed"], msg=str(rep_ws))
                    self.assertEqual(
                        Path(rep_ws["plugin_dir"]),
                        ws_dir / ".agent" / "plugins" / "aemu-harness",
                    )

                    rep_global = pbi.install_harness_plugin(
                        source_plugin_dir=src)
                    expected_global = (home_dir / ".gemini" / "config" /
                                       "plugins" / "aemu-harness")
                    self.assertTrue(rep_global["installed"],
                                    msg=str(rep_global))
                    self.assertEqual(
                        Path(rep_global["plugin_dir"]).resolve(),
                        expected_global.resolve(),
                    )
                    st = pbi.get_harness_plugin_status(source_plugin_dir=src)
                    self.assertTrue(st["installed"])
                    rm = pbi.uninstall_harness_plugin()
                    self.assertTrue(rm["removed"])
                    self.assertFalse(expected_global.exists())
            finally:
                os.umask(old_umask)


class UninstallSafetyTest(unittest.TestCase):
    """Tests `uninstall_harness_plugin` for dirs, symlinks, files, missing."""

    def test_uninstall_removes_directory_and_reports_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / _UTF8_TAG / "aemu-harness"
            dest.mkdir(parents=True)
            (dest / "nested.txt").write_text("hi\n", encoding="utf-8")
            self.assertEqual(
                pbi.uninstall_harness_plugin(target_dir=dest),
                {
                    "removed": True,
                    "plugin_dir": str(dest)
                },
            )
            self.assertFalse(dest.exists())
            self.assertEqual(
                pbi.uninstall_harness_plugin(target_dir=dest),
                {
                    "removed": False,
                    "plugin_dir": str(dest)
                },
            )

    def test_uninstall_unlinks_live_and_dangling_symlinks_safely(self) -> None:
        if not can_create_symlinks():
            self.skipTest("Symlinks unavailable on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            target_dir = base / "external_target"
            target_dir.mkdir(parents=True)
            sentinel = target_dir / "keep.txt"
            sentinel.write_text("do not delete\n", encoding="utf-8")

            live_link = base / "live_link"
            os.symlink(target_dir, live_link)
            res_live = pbi.uninstall_harness_plugin(target_dir=live_link)
            self.assertEqual(res_live, {
                "removed": True,
                "plugin_dir": str(live_link)
            })
            self.assertFalse(os.path.lexists(live_link))
            self.assertTrue(sentinel.is_file())

            dangling = base / "dangling_link"
            os.symlink(base / "does_not_exist", dangling)
            res_dangling = pbi.uninstall_harness_plugin(target_dir=dangling)
            self.assertEqual(res_dangling, {
                "removed": True,
                "plugin_dir": str(dangling)
            })
            self.assertFalse(os.path.lexists(dangling))

    def test_uninstall_does_not_delete_regular_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            regular = Path(tmp) / _UTF8_TAG / "not_a_dir"
            regular.parent.mkdir(parents=True)
            regular.write_text("preserve\n", encoding="utf-8")
            res = pbi.uninstall_harness_plugin(target_dir=regular)
            self.assertEqual(res, {
                "removed": False,
                "plugin_dir": str(regular)
            })
            self.assertTrue(regular.is_file())


class FaultEnvelopeTest(unittest.TestCase):
    """Focused exception-envelope tests for install and status entrypoints."""

    def test_install_refuses_when_source_dir_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            dest = base / "plugins" / "aemu-harness"
            missing_src = base / "missing_src"
            missing_src.mkdir(parents=True)
            with capture_warnings_and_stdout() as (records, stdout_buf):
                rep = pbi.install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=missing_src,
                    cli_command="emu-dev-cli",
                    pstack_skills="omit",
                )
            self.assertFalse(rep["installed"])
            self.assertIn("Could not locate bundled", rep["error"])
            self.assertEqual(rep["pstack_skills"]["requested_mode"], "omit")
            self.assertEqual(stdout_buf.getvalue(), "")
            self.assertTrue(records)

    def test_install_refuses_corrupt_plugin_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            dest = base / "plugins" / "aemu-harness"
            bad_src = build_plugin_source_tree(base / "bad_src",
                                               plugin_json="{invalid")
            with capture_warnings_and_stdout() as (records, _):
                rep = pbi.install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=bad_src,
                    cli_command="emu-dev-cli",
                )
            self.assertFalse(rep["installed"])
            self.assertIn("plugin.json", rep["error"])
            self.assertTrue(records)

    def test_install_catches_exception_before_report_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / _UTF8_TAG / "plugins" / "aemu-harness"
            with _swap_attr(
                    pbi,
                    "resolve_bundled_plugin_source_dir",
                    make_raising(RuntimeError("boom before report")),
            ), capture_warnings_and_stdout() as (records, _):
                rep = pbi.install_harness_plugin(target_dir=dest,
                                                 cli_command="emu-dev-cli")
            self.assertFalse(rep["installed"])
            self.assertIn("boom before report", rep["error"])
            self.assertEqual(
                rep["pstack_skills"]["problems"][0]["code"],
                "install_exception",
            )
            self.assertTrue(records)

    def test_install_preserves_prior_problems_on_post_install_exception(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            dest = base / "plugins" / "aemu-harness"
            good_src = build_plugin_source_tree(base / "good_src")
            prior_problem = pb.BundleProblem("note", str(dest), "prior")
            fake_report = {
                "installed": True,
                "plugin_dir": str(dest),
                "cli_command": "emu-dev-cli",
                "installed_files": [],
                "pstack_skills": {
                    "problems": []
                },
            }
            fake_bundle = types.SimpleNamespace(
                DEFAULT_FS=pb.DEFAULT_FS,
                PluginBundleSpec=pb.PluginBundleSpec,
                execute_reconciled_install=lambda **_kw: types.SimpleNamespace(
                    report=fake_report,
                    problems=(prior_problem,),
                    outcome="installed",
                ),
            )
            with _swap_attr(
                    pbi,
                    "resolve_bundled_plugin_source_dir",
                    lambda _s: good_src,
            ), _swap_attr(pbi, "_load_plugin_bundle",
                          lambda: fake_bundle), _swap_attr(
                              pbi,
                              "_load_installer_config",
                              make_raising(RuntimeError("config blowup")),
                          ), capture_warnings_and_stdout() as (records, _):
                rep = pbi.install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=good_src,
                    cli_command="emu-dev-cli",
                )
            self.assertFalse(rep["installed"])
            self.assertIn("config blowup", rep["error"])
            codes = [p["code"] for p in rep["pstack_skills"]["problems"]]
            self.assertEqual(codes, ["note", "install_exception"])
            self.assertTrue(records)

    def test_status_handles_missing_source_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / _UTF8_TAG
            dest = base / "plugins" / "aemu-harness"
            missing = base / "missing_src"
            missing.mkdir(parents=True)

            st_no_src = pbi.get_harness_plugin_status(target_dir=dest,
                                                      source_plugin_dir=missing)
            self.assertEqual(st_no_src["refresh_due"], pb.REFRESH_UNKNOWN)

            with _swap_attr(
                    pbi,
                    "_load_plugin_bundle",
                    make_raising(ModuleNotFoundError("no bundle")),
            ), capture_warnings_and_stdout() as (rec_unavail, _):
                st_unavail = pbi.get_harness_plugin_status(target_dir=dest)
            self.assertEqual(st_unavail["refresh_reason"],
                             "plugin_bundle_unavailable")
            self.assertTrue(rec_unavail)

            boom_bundle = types.SimpleNamespace(
                DEFAULT_FS=pb.DEFAULT_FS,
                PluginBundleSpec=pb.PluginBundleSpec,
                inspect_installed_plugin_status=make_raising(
                    RuntimeError("inspect crash")),
            )
            with _swap_attr(
                    pbi, "_load_plugin_bundle",
                    lambda: boom_bundle), capture_warnings_and_stdout() as (
                        rec_err, _):
                st_boom = pbi.get_harness_plugin_status(target_dir=dest)
            self.assertEqual(st_boom["refresh_reason"], "status_exception")
            self.assertIn("inspect crash", st_boom["problems"][0]["detail"])
            self.assertTrue(rec_err)

            err_bundle = types.SimpleNamespace(
                DEFAULT_FS=pb.DEFAULT_FS,
                PluginBundleSpec=pb.PluginBundleSpec,
                inspect_installed_plugin_status=lambda **_kw: types.
                SimpleNamespace(
                    status={
                        "refresh_due": "unknown",
                        "installed": False
                    },
                    problems=(),
                    error="soft error",
                ),
            )
            with _swap_attr(
                    pbi, "_load_plugin_bundle",
                    lambda: err_bundle), capture_warnings_and_stdout() as (
                        rec_soft, _):
                st_soft = pbi.get_harness_plugin_status(target_dir=dest)
            self.assertEqual(st_soft["refresh_due"], "unknown")
            self.assertTrue(
                any("soft error" in r.getMessage() for r in rec_soft))

    def test_fresh_loader_fallback_returns_canonical_module(self) -> None:
        self.assertIs(_load_fresh_plugin_installer_module(None), pbi)

    def test_is_plugin_bundle_module_includes_user_home_submodules(self) -> None:
        self.assertTrue(pbi._is_plugin_bundle_module("install.user_home_fs"))
        self.assertTrue(pbi._is_plugin_bundle_module("install.user_home_posix"))
        self.assertFalse(pbi._is_plugin_bundle_module("install.plugin_bundle_installer"))
        self.assertFalse(pbi._is_plugin_bundle_module("install.installer"))

    def test_uninstall_harness_plugin_respects_injected_fs_and_pstack_readonly(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            (dest / "marker.txt").write_text("hi", encoding="utf-8")

            calls: list[Path] = []
            real_rmtree = pb.DEFAULT_FS.rmtree
            fake_fs = types.SimpleNamespace(
                lstat=os.lstat,
                unlink=os.unlink,
                rmtree=lambda p: (calls.append(Path(p)), real_rmtree(p)),
            )
            res = pbi.uninstall_harness_plugin(target_dir=dest, fs=fake_fs)
            self.assertTrue(res["removed"])
            self.assertEqual(calls, [dest])
            self.assertFalse(dest.exists())

            # Uninstall a symlink without deleting target directory.
            tgt = base / "real_target"
            tgt.mkdir()
            (tgt / "keep.txt").write_text("safe", encoding="utf-8")
            link = base / "plugins" / "link-harness"
            os.symlink(tgt, link)
            res_link = pbi.uninstall_harness_plugin(target_dir=link)
            self.assertTrue(res_link["removed"])
            self.assertFalse(link.is_symlink())
            self.assertTrue((tgt / "keep.txt").is_file())

            # Missing target is a clean no-op.
            res_missing = pbi.uninstall_harness_plugin(
                target_dir=base / "plugins" / "absent"
            )
            self.assertFalse(res_missing["removed"])

            # Target home dir resolves explicit home_dir verbatim.
            self.assertEqual(
                pbi.get_default_plugin_dest_dir(home_dir=base),
                base / ".gemini" / "config" / "plugins" / pbi.PLUGIN_DIR_NAME,
            )

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks")
    def test_symlinked_gemini_config_works_and_rejects_nested_symlinks(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            x20_cfg = base / "x20_target" / "config"
            x20_cfg.mkdir(parents=True, mode=0o700)
            (home / ".gemini").mkdir(parents=True, mode=0o700)
            os.symlink(str(x20_cfg), str(home / ".gemini" / "config"))
            src = build_standard_reconciliation_fixture(base / "src")
            cli_src = build_minimal_cli_src(base / "cli_src")

            with _temp_home_and_cwd(home, base):
                rep = pbi.install_harness_plugin(
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                    cli_src_dir=cli_src,
                )
                self.assertTrue(rep["installed"], msg=str(rep))
                st = pbi.get_harness_plugin_status(
                    source_plugin_dir=src, cli_src_dir=cli_src
                )
                self.assertTrue(st["installed"], msg=str(st))
                self.assertEqual(st["refresh_due"], pb.REFRESH_NOT_DUE)

                uninst = pbi.uninstall_harness_plugin()
                self.assertTrue(uninst["removed"], msg=str(uninst))

                # Symlink inside .gemini/config/plugins is rejected.
                (x20_cfg / "plugins").rmdir()
                escape_dir = base / "escape_plugins"
                escape_dir.mkdir()
                os.symlink(str(escape_dir), str(x20_cfg / "plugins"))
                rep_bad = pbi.install_harness_plugin(
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                    cli_src_dir=cli_src,
                )
                self.assertFalse(rep_bad["installed"])
                self.assertIn("Refused to follow symlink",
                              rep_bad.get("error", ""))

    def test_pstack_skills_preference_roundtrip_override_and_fault_fallback(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(base / "src")
            cli_src = build_minimal_cli_src(base / "cli_src")
            state_file = base / "state.json"

            p1 = base / "inst1" / "plugins"
            (p1 / "pstack" / "skills" / "alpha").mkdir(parents=True)
            (p1 / "pstack" / "plugin.json").write_text("{}\n", encoding="utf-8")
            dest1 = p1 / "aemu-harness"
            p2 = base / "inst2" / "plugins"
            (p2 / "pstack" / "skills" / "alpha").mkdir(parents=True)
            (p2 / "pstack" / "plugin.json").write_text("{}\n", encoding="utf-8")
            dest2 = p2 / "aemu-harness"

            prev_env = os.environ.get(psp.ENV_HARNESS_INSTALL_STATE_FILE)
            os.environ[psp.ENV_HARNESS_INSTALL_STATE_FILE] = str(state_file)
            try:
                psp.write_pstack_skills_preference(dest1, "bundle", state_file=state_file)
                rep1 = pbi.install_harness_plugin(
                    target_dir=dest1, source_plugin_dir=src, cli_command="emu-dev-cli",
                    cli_src_dir=cli_src, pstack_skills=None,
                )
                self.assertTrue(rep1["installed"], msg=str(rep1))
                self.assertEqual(rep1["pstack_skills"]["requested_mode"], "bundle")
                self.assertEqual(rep1["pstack_skills"]["effective_mode"], "bundle")
                self.assertTrue((dest1 / "skills" / "alpha").is_dir())

                st1 = pbi.get_harness_plugin_status(
                    target_dir=dest1, source_plugin_dir=src, cli_src_dir=cli_src
                )
                self.assertEqual(st1["probed_mode"], "bundle")
                self.assertEqual(st1["refresh_due"], pb.REFRESH_NOT_DUE)

                # Different destination remains isolated and resolves auto -> omit.
                rep2 = pbi.install_harness_plugin(
                    target_dir=dest2, source_plugin_dir=src, cli_command="emu-dev-cli",
                    cli_src_dir=cli_src, pstack_skills=None,
                )
                self.assertTrue(rep2["installed"], msg=str(rep2))
                self.assertEqual(rep2["pstack_skills"]["effective_mode"], "omit")
                self.assertFalse((dest2 / "skills" / "alpha").exists())

                # Explicit auto overrides stored bundle for dest1.
                rep1_auto = pbi.install_harness_plugin(
                    target_dir=dest1, source_plugin_dir=src, cli_command="emu-dev-cli",
                    cli_src_dir=cli_src, pstack_skills="auto",
                )
                self.assertTrue(rep1_auto["installed"])
                self.assertEqual(rep1_auto["pstack_skills"]["effective_mode"], "omit")
                self.assertFalse((dest1 / "skills" / "alpha").exists())

                # Corrupt state JSON falls back safely to auto with named problem.
                state_file.write_text("{corrupt", encoding="utf-8")
                rep_corrupt = pbi.install_harness_plugin(
                    target_dir=dest1, source_plugin_dir=src, cli_command="emu-dev-cli",
                    cli_src_dir=cli_src, pstack_skills=None,
                )
                self.assertTrue(rep_corrupt["installed"])
                self.assertEqual(rep_corrupt["pstack_skills"]["effective_mode"], "omit")
                self.assertTrue(
                    any(p["code"] == "invalid_preference_json"
                        for p in rep_corrupt["pstack_skills"]["problems"])
                )
                st_corrupt = pbi.get_harness_plugin_status(
                    target_dir=dest1, source_plugin_dir=src, cli_src_dir=cli_src
                )
                self.assertTrue(
                    any(p["code"] == "invalid_preference_json" for p in st_corrupt["problems"])
                )
            finally:
                if prev_env is None:
                    os.environ.pop(psp.ENV_HARNESS_INSTALL_STATE_FILE, None)
                else:
                    os.environ[psp.ENV_HARNESS_INSTALL_STATE_FILE] = prev_env


if __name__ == "__main__":
    unittest.main()
