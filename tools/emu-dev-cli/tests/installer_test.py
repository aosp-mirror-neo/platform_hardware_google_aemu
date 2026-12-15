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

"""Unit tests for installer and update logic."""

import argparse
import contextlib
import errno
import importlib.util
import io
import os
from pathlib import Path
import platform
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from unittest.mock import MagicMock, patch

SRC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"
)

import install
import install.env_setup
from install import installer as installer_mod
from install.installer import (
    cleanup_legacy_workspace_files,
    copy_src_to_release_lib,
    install_launcher_with_sudo,
    install_launcher_wrapper,
    install_skill,
    refresh_installed_harness_plugin,
    resolve_built_artifact,
    run_install_cmd,
)
from install.release_copy import (
    RELEASE_SRC_ASSET_EXTENSIONS,
    copy_executable,
    safe_copy2,
    safe_unlink,
    stage_auxiliary_binary,
    stage_launcher_runfiles,
)
from install.resource_monitor_bundle import (
    BUNDLED_MONITOR_REL_PATH,
    MONITOR_SCRIPT_NAME,
    built_runfiles_candidates,
    copy_resource_monitor_to_release_lib,
)
from install.sidecar_restart import restart_running_harness_sidecars
from lib import resource_monitor as rm
from commands.update_cmd import BAZEL_TARGET, _resolve_installer_hooks, run_update_cmd
from lib.workspace import (
    EMU_DEV_CLI_REPO_RELPATH,
    WorkspacePathResolver,
    get_default_release_dir,
)
from testlib.plugin_bundle_fixtures import can_create_symlinks


class InstallerTest(unittest.TestCase):
    """Tests for emu-dev-cli installer and update command."""

    @patch("install.installer.BazelRunner")
    def test_resolve_built_artifact_success(self, mock_runner_cls):
        """Verifies resolve_built_artifact returns the matching executable from cquery."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir).resolve()
            fake_bin = tmp_path / "emu-dev-cli"
            fake_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            if platform.system().lower() != "windows":
                fake_bin.chmod(0o755)

            mock_runner = MagicMock()
            mock_runner.query_artifacts.return_value = [fake_bin]
            mock_runner_cls.return_value = mock_runner

            result = resolve_built_artifact(
                str(tmp_path), "@aemu//tools/emu-dev-cli:emu-dev-cli", "emu-dev-cli"
            )
            self.assertEqual(result, str(fake_bin))
            mock_runner.query_artifacts.assert_called_once_with(
                ["@aemu//tools/emu-dev-cli:emu-dev-cli"], cwd=tmp_path
            )

    @patch("install.installer.BazelRunner")
    def test_resolve_built_artifact_not_executable(self, mock_runner_cls):
        """Verifies resolve_built_artifact skips non-executable files on POSIX."""
        if platform.system().lower() == "windows":
            self.skipTest("Permission test not applicable on Windows")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir).resolve()
            fake_bin = tmp_path / "emu-dev-cli"
            fake_bin.write_text("not executable", encoding="utf-8")
            fake_bin.chmod(0o644)

            mock_runner = MagicMock()
            mock_runner.query_artifacts.return_value = [fake_bin]
            mock_runner_cls.return_value = mock_runner

            result = resolve_built_artifact(
                str(tmp_path), "@aemu//tools/emu-dev-cli:emu-dev-cli", "emu-dev-cli"
            )
            self.assertIsNone(result)

    @patch("install.installer.BazelRunner")
    def test_resolve_built_artifact_cquery_failure(self, mock_runner_cls):
        """Verifies resolve_built_artifact handles cquery exceptions gracefully."""
        mock_runner = MagicMock()
        mock_runner.query_artifacts.side_effect = RuntimeError("cquery failed")
        mock_runner_cls.return_value = mock_runner

        with tempfile.TemporaryDirectory() as tmpdir:
            result = resolve_built_artifact(
                tmpdir, "@aemu//tools/emu-dev-cli:emu-dev-cli", "emu-dev-cli"
            )
            self.assertIsNone(result)

    @patch("install.installer.BazelRunner")
    def test_resolve_built_artifact_empty(self, mock_runner_cls):
        """Verifies resolve_built_artifact returns None when cquery yields no files."""
        mock_runner = MagicMock()
        mock_runner.query_artifacts.return_value = []
        mock_runner_cls.return_value = mock_runner

        with tempfile.TemporaryDirectory() as tmpdir:
            result = resolve_built_artifact(
                tmpdir, "@aemu//tools/emu-dev-cli:emu-dev-cli", "emu-dev-cli"
            )
            self.assertIsNone(result)

    def test_install_launcher_wrapper(self):
        """Verifies install_launcher_wrapper installs binary and python libraries."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir).resolve()

            fake_built_bin = tmp_path / "built_emu_dev_cli"
            fake_built_bin.write_text("#!/bin/sh\necho built\n", encoding="utf-8")
            if platform.system().lower() != "windows":
                fake_built_bin.chmod(0o755)

            fake_release_dir = tmp_path / "release"
            dest_launcher = tmp_path / "bin" / "emu-dev-cli"

            fake_src = tmp_path / "src"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('hello')\n")

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(fake_release_dir),
            ), patch(
                "install.installer.resolve_built_artifact",
                return_value=None,
            ):
                install_launcher_wrapper(
                    str(fake_built_bin),
                    str(dest_launcher),
                    source_dir=str(fake_src),
                )

            release_bin_name = "emu-dev-cli.exe" if platform.system().lower() == "windows" else "emu-dev-cli"
            installed_release_bin = fake_release_dir / release_bin_name
            self.assertTrue(installed_release_bin.exists())

            installed_main = fake_release_dir / "lib" / "__main__.py"
            self.assertTrue(installed_main.exists())

            (fake_src / "templates").mkdir(parents=True, exist_ok=True)
            (fake_src / "templates" / "gerrit_ui_polygerrit.html").write_text(
                "<!DOCTYPE html><title>测试_🚀_é</title>\n", encoding="utf-8"
            )
            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(fake_release_dir),
            ), patch(
                "install.installer.resolve_built_artifact",
                return_value=None,
            ):
                install_launcher_wrapper(
                    str(fake_built_bin),
                    str(dest_launcher),
                    source_dir=str(fake_src),
                )
            installed_tpl = fake_release_dir / "lib" / "templates" / "gerrit_ui_polygerrit.html"
            self.assertTrue(installed_tpl.is_file())
            self.assertIn("测试_🚀_é", installed_tpl.read_text(encoding="utf-8"))

            self.assertTrue(dest_launcher.exists())
            self.assertTrue((fake_release_dir / "version.json").is_file())

    def test_install_skill(self):
        """Verifies install_skill writes SKILL.md to the gemini skills directories."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir).resolve()
            with patch("os.path.expanduser", return_value=str(tmp_path)):
                installed_files = install_skill(source_dir=None)

            self.assertTrue(len(installed_files) > 0)
            for skill_file in installed_files:
                self.assertTrue(os.path.exists(skill_file))
                self.assertTrue(skill_file.endswith("SKILL.md"))
                with open(skill_file, "r", encoding="utf-8") as f:
                    content = f.read()
                self.assertIn("emu-dev-cli", content)
                self.assertIn("flakiness", content)

    @patch("commands.init_cmd.install_skill", return_value=[])
    @patch("commands.init_cmd.load_config", return_value={"source_directories": {"emu-main-next": "/tmp"}})
    def test_run_init_exits_on_failure(self, mock_load_config, mock_install_skill):
        """Verifies run_init exits with code 1 when skill installation fails."""
        from commands.init_cmd import run_init

        args = argparse.Namespace(json=True)
        res = run_init(args)
        self.assertEqual(res.exit_code, 1)

    @patch("commands.update_cmd.ensure_codesearch_urls_config")
    @patch("commands.update_cmd.install_skill")
    @patch("commands.update_cmd.install_launcher_wrapper")
    @patch("commands.update_cmd.resolve_built_artifact")
    @patch("commands.update_cmd.subprocess.run")
    @patch("commands.update_cmd.find_bazel_cmd", return_value="bazel")
    @patch("commands.update_cmd.get_source_directory")
    def test_run_update_cmd_success(
        self,
        mock_get_source,
        mock_find_bazel,
        mock_subproc,
        mock_resolve,
        mock_install_wrapper,
        mock_install_skill,
        mock_ensure_config,
    ):
        """Verifies successful run_update_cmd flow."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir).resolve()
            mock_get_source.return_value = str(tmp_path)
            mock_subproc.return_value = MagicMock(returncode=0)
            mock_install_skill.return_value = ["/mock/SKILL.md"]

            fake_bin = tmp_path / "bin" / "emu-dev-cli"
            fake_bin.parent.mkdir(parents=True, exist_ok=True)
            fake_bin.write_text("#!/bin/sh\n")
            if platform.system().lower() != "windows":
                fake_bin.chmod(0o755)
            mock_resolve.return_value = str(fake_bin)

            args = argparse.Namespace(
                path=str(tmp_path / "installed_bin"),
                json=True,
                verbose=False,
            )

            with patch(
                "commands.update_cmd.get_release_package_directory",
                return_value=str(tmp_path / "release"),
            ):
                res = run_update_cmd(args)
            self.assertEqual(res.exit_code, 0)

            mock_subproc.assert_called_once()
            call_cmd = mock_subproc.call_args[0][0]
            self.assertEqual(call_cmd[0], "bazel")
            self.assertEqual(call_cmd[1], "build")
            self.assertIn(BAZEL_TARGET, call_cmd)

            mock_resolve.assert_called_once_with(
                str(tmp_path), BAZEL_TARGET, "emu-dev-cli"
            )
            mock_install_wrapper.assert_called_once_with(
                str(tmp_path / "bin" / "emu-dev-cli"),
                str(tmp_path / "installed_bin"),
                source_dir=str(tmp_path),
            )
            mock_install_skill.assert_called_once()
            mock_ensure_config.assert_called_once()

    @patch("commands.update_cmd.subprocess.run")
    @patch("commands.update_cmd.find_bazel_cmd", return_value="bazel")
    @patch("commands.update_cmd.get_source_directory")
    def test_run_update_cmd_build_failure(
        self, mock_get_source, mock_find_bazel, mock_subproc
    ):
        """Verifies run_update_cmd exits with error when Bazel build fails."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mock_get_source.return_value = tmpdir
            mock_subproc.return_value = MagicMock(returncode=2, stderr="Build failed")

            args = argparse.Namespace(path=None, json=True, verbose=False)
            res = run_update_cmd(args)
            self.assertEqual(res.exit_code, 2)

    @patch("commands.update_cmd.resolve_built_artifact", return_value=None)
    @patch("commands.update_cmd.subprocess.run")
    @patch("commands.update_cmd.find_bazel_cmd", return_value="bazel")
    @patch("commands.update_cmd.get_source_directory")
    def test_run_update_cmd_resolution_failure(
        self, mock_get_source, mock_find_bazel, mock_subproc, mock_resolve
    ):
        """Verifies run_update_cmd exits with error when artifact cannot be resolved."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mock_get_source.return_value = tmpdir
            mock_subproc.return_value = MagicMock(returncode=0)

            args = argparse.Namespace(path=None, json=True, verbose=False)
            res = run_update_cmd(args)
            self.assertEqual(res.exit_code, 1)

    @patch("commands.update_cmd.os.getcwd", return_value="/nonexistent")
    @patch("commands.update_cmd.get_source_directory", return_value=None)
    def test_run_update_cmd_missing_source_directory(
        self, mock_get_source, mock_getcwd
    ):
        """Verifies run_update_cmd exits when no valid source directory is found."""
        args = argparse.Namespace(path=None, json=True, verbose=False)
        res = run_update_cmd(args)
        self.assertEqual(res.exit_code, 1)

    def test_cleanup_legacy_workspace_files_removes_matching_and_keeps_modified(self):
        """Verifies cleanup removes files matching legacy SHA-256 and keeps user-modified files."""
        import hashlib

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()

            template_agents_dir = root / "hardware" / "google" / "aemu" / "agents"
            template_agents_dir.mkdir(parents=True, exist_ok=True)
            legacy_agents_content = "# Legacy AEMU Agentic Workflow\n"
            (template_agents_dir / "AGENTS.md").write_text(
                legacy_agents_content, encoding="utf-8"
            )

            root_agents_md = root / "AGENTS.md"
            root_agents_md.write_text(legacy_agents_content, encoding="utf-8")

            template_gemini_agents = template_agents_dir / ".gemini" / "agents"
            template_gemini_agents.mkdir(parents=True, exist_ok=True)
            legacy_evolver_content = "# Role: Evolution Engine\n"
            (template_gemini_agents / "evolver.md").write_text(
                legacy_evolver_content, encoding="utf-8"
            )

            gemini_dir = root / ".gemini"
            (gemini_dir / "agents").mkdir(parents=True, exist_ok=True)
            matching_evolver = gemini_dir / "agents" / "evolver.md"
            matching_evolver.write_text(legacy_evolver_content, encoding="utf-8")

            custom_agent = gemini_dir / "agents" / "my_custom_agent.md"
            custom_agent.write_text("# User Custom Agent - DO NOT DELETE\n", encoding="utf-8")

            res = cleanup_legacy_workspace_files(root)

            self.assertFalse(root_agents_md.exists())
            self.assertFalse(matching_evolver.exists())
            self.assertIn("AGENTS.md", res["removed_files"])
            self.assertIn(".gemini/agents/evolver.md", res["removed_files"])

            self.assertTrue(custom_agent.exists())
            self.assertIn(".gemini/agents/my_custom_agent.md", res["kept_files"])

    def test_cleanup_legacy_workspace_files_prunes_empty_gemini_dir(self):
        """Verifies cleanup removes the .gemini directory when all files inside match legacy hashes."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            template_dir = root / "hardware" / "google" / "aemu" / "agents" / ".gemini"
            template_dir.mkdir(parents=True, exist_ok=True)
            settings_content = '{"theme": "dark"}\n'
            (template_dir / "settings.json").write_text(settings_content, encoding="utf-8")

            gemini_dir = root / ".gemini"
            gemini_dir.mkdir(parents=True, exist_ok=True)
            (gemini_dir / "settings.json").write_text(settings_content, encoding="utf-8")

            res = cleanup_legacy_workspace_files(root)
            self.assertIn(".gemini/settings.json", res["removed_files"])
            self.assertEqual(res["kept_files"], [])
            self.assertFalse(gemini_dir.exists())

    def test_cleanup_legacy_workspace_files_policy_toml_crlf_and_unicode_paths(self):
        """Verifies CRLF policy TOML variants, invalid UTF-8 tolerance, and non-ASCII paths."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            policies_tpl = (
                root / "hardware" / "google" / "aemu" / "agents" / ".gemini" / "policies"
            )
            policies_tpl.mkdir(parents=True)
            (policies_tpl / "base.toml").write_bytes(b'name = "base"\r\n')
            (policies_tpl / "bad.toml").write_bytes(b"\xff\xfeinvalid")
            agents_tpl = root / "hardware" / "google" / "aemu" / "agents"
            (agents_tpl / "AGENTS.md").write_text("# Legacy UTF-8\n", encoding="utf-8")

            ws_policies = root / ".gemini" / "policies"
            ws_policies.mkdir(parents=True)
            variant_text = (
                'name = "base"\n'
                '\n[[rule]]\ntoolName = "run_shell_command"\n'
                'commandPrefix = ["bazel "]\ndecision = "allow"\npriority = 100\n'
            )
            (ws_policies / "base.toml").write_text(
                variant_text, encoding="utf-8", newline="\n"
            )

            unicode_dir = root / ".gemini" / "täst_中文_🚀"
            unicode_dir.mkdir(parents=True)
            (unicode_dir / "José.md").write_text("# Legacy UTF-8\n", encoding="utf-8")
            (unicode_dir / "custom_中文.md").write_text("custom\n", encoding="utf-8")

            res = cleanup_legacy_workspace_files(root, quiet=True)
            self.assertEqual(
                sorted(res["removed_files"]),
                [".gemini/policies/base.toml", ".gemini/täst_中文_🚀/José.md"],
            )
            self.assertEqual(res["kept_files"], [".gemini/täst_中文_🚀/custom_中文.md"])

    def test_dynamic_sibling_loading_missing_spec_and_sys_modules_rollback(self):
        """Verifies non-package installer loading, missing-spec ImportError, and rollback."""
        installer_path = Path(installer_mod.__file__).resolve()
        fresh_name = "_test_dynamic_installer_reload"
        spec = importlib.util.spec_from_file_location(fresh_name, str(installer_path))
        self.assertIsNotNone(spec)
        try:
            loaded = installer_mod._exec_fresh_module(fresh_name, spec)
            self.assertTrue(callable(loaded.cleanup_legacy_workspace_files))
            self.assertEqual(
                loaded._legacy_cleanup.__name__, "_emu_dev_cli_source_install_legacy_cleanup"
            )
        finally:
            sys.modules.pop(fresh_name, None)
            sys.modules.pop("_emu_dev_cli_source_install_legacy_cleanup", None)

        with patch("importlib.util.spec_from_file_location", return_value=None):
            with self.assertRaises(ImportError) as err_ctx:
                installer_mod._load_install_sibling("missing_mod")
        self.assertIn("emu-dev-cli update", str(err_ctx.exception))

        sentinel = types.ModuleType("_test_rollback_mod")
        sys.modules["_test_rollback_mod"] = sentinel
        boom_spec = types.SimpleNamespace(
            loader=types.SimpleNamespace(
                exec_module=MagicMock(side_effect=RuntimeError("exec boom"))
            )
        )
        try:
            with patch(
                "importlib.util.module_from_spec",
                return_value=types.ModuleType("_test_rollback_mod"),
            ):
                with self.assertRaises(RuntimeError):
                    installer_mod._exec_fresh_module("_test_rollback_mod", boom_spec)
            self.assertIs(sys.modules.get("_test_rollback_mod"), sentinel)
        finally:
            sys.modules.pop("_test_rollback_mod", None)

    def test_cleanup_legacy_workspace_files_removes_symlinks_and_records_unlink_errors(self):
        """Verifies cleanup unlinks file/broken/dir symlinks safely and records unlink errors."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            ext_file = root / "external_keep.txt"
            ext_file.write_text("keep", encoding="utf-8")
            ext_dir = root / "external_dir"
            ext_dir.mkdir()
            (ext_dir / "nested.txt").write_text("keep_dir", encoding="utf-8")

            gemini_dir = root / ".gemini"
            gemini_dir.mkdir()
            os.symlink(ext_file, gemini_dir / "file_link.md")
            os.symlink(root / "missing_target", gemini_dir / "broken_link.md")
            os.symlink(ext_dir, gemini_dir / "dir_link", target_is_directory=True)
            os.symlink(
                root / "missing_dir",
                gemini_dir / "broken_dir_link",
                target_is_directory=True,
            )

            res = cleanup_legacy_workspace_files(root, quiet=True)
            self.assertEqual(
                sorted(res["removed_files"]),
                [
                    ".gemini/broken_dir_link",
                    ".gemini/broken_link.md",
                    ".gemini/dir_link",
                    ".gemini/file_link.md",
                ],
            )
            self.assertEqual(res["kept_files"], [])
            self.assertFalse(gemini_dir.exists())
            self.assertEqual(ext_file.read_text(encoding="utf-8"), "keep")
            self.assertEqual((ext_dir / "nested.txt").read_text(encoding="utf-8"), "keep_dir")

            gemini_dir.mkdir()
            win_broken_dir = gemini_dir / "win_broken_dir"
            os.symlink(root / "missing_win_dir", win_broken_dir, target_is_directory=True)
            is_real_windows = platform.system().lower() == "windows"
            orig_lstat = Path.lstat
            orig_rmdir = Path.rmdir
            orig_unlink = Path.unlink
            rmdir_calls: list[Path] = []

            def _fake_win_lstat(path_self: Path):
                st = orig_lstat(path_self)
                if path_self == win_broken_dir:
                    return types.SimpleNamespace(st_mode=st.st_mode, st_file_attributes=0x10)
                return st

            def _fake_win_rmdir(path_self: Path) -> None:
                if path_self == win_broken_dir:
                    rmdir_calls.append(path_self)
                    (orig_rmdir if is_real_windows else orig_unlink)(path_self)
                    return
                orig_rmdir(path_self)

            with patch(
                "install.legacy_cleanup.platform.system", return_value="Windows"
            ), patch.object(Path, "lstat", _fake_win_lstat), patch.object(
                Path, "rmdir", _fake_win_rmdir
            ), patch.object(
                Path, "unlink", side_effect=AssertionError("expected rmdir on Windows dir link")
            ):
                win_res = cleanup_legacy_workspace_files(root, quiet=True)
            self.assertEqual(win_res["removed_files"], [".gemini/win_broken_dir"])
            self.assertEqual(rmdir_calls, [win_broken_dir])
            self.assertFalse(gemini_dir.exists())

            gemini_dir.mkdir()
            os.symlink(ext_file, gemini_dir / "locked_link.md")
            with patch("install.legacy_cleanup.Path.unlink", side_effect=OSError("busy")):
                err_res = cleanup_legacy_workspace_files(root, quiet=True)
            self.assertEqual(err_res["removed_files"], [])
            self.assertEqual(err_res["kept_files"], [".gemini/locked_link.md"])
            self.assertTrue((gemini_dir / "locked_link.md").is_symlink())

    def test_cleanup_legacy_windows_file_symlink_to_dir_uses_unlink(self):
        """Verifies a Windows file symlink targeting a directory uses unlink, not rmdir."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            ext_dir = root / "external_dir"
            ext_dir.mkdir()
            gemini_dir = root / ".gemini"
            gemini_dir.mkdir()
            file_to_dir = gemini_dir / "file_link_to_dir"
            os.symlink(ext_dir, file_to_dir, target_is_directory=False)
            orig_lstat = Path.lstat
            orig_unlink = Path.unlink
            unlink_calls: list[Path] = []

            def _fake_file_lstat(path_self: Path):
                st = orig_lstat(path_self)
                if path_self == file_to_dir:
                    return types.SimpleNamespace(st_mode=st.st_mode, st_file_attributes=0x400)
                return st

            def _track_unlink(path_self: Path) -> None:
                unlink_calls.append(path_self)
                orig_unlink(path_self)

            with patch(
                "install.legacy_cleanup.platform.system", return_value="Windows"
            ), patch.object(Path, "lstat", _fake_file_lstat), patch.object(
                Path, "unlink", _track_unlink
            ):
                res = cleanup_legacy_workspace_files(root, quiet=True)
            self.assertEqual(res["removed_files"], [".gemini/file_link_to_dir"])
            self.assertEqual(unlink_calls, [file_to_dir])
            self.assertTrue(ext_dir.is_dir())

    def test_resolve_installer_hooks_loads_updated_installer_from_source_dir(self):
        """Verifies _resolve_installer_hooks loads fresh installer.py from source_dir."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            installer_dir = (
                root / "hardware" / "google" / "aemu" / "tools" / "emu-dev-cli" / "src" / "install"
            )
            installer_dir.mkdir(parents=True, exist_ok=True)
            (installer_dir / "installer.py").write_text(
                "def install_launcher_wrapper(built_bin, dest_path, source_dir=None):\n"
                "    return 'fresh_wrapper'\n"
                "def install_skill(source_dir=None):\n"
                "    return ['fresh_skill']\n",
                encoding="utf-8",
            )

            wrapper_fn, skill_fn = _resolve_installer_hooks(str(root))
            self.assertEqual(wrapper_fn("bin", "dest"), "fresh_wrapper")
            self.assertEqual(skill_fn(), ["fresh_skill"])

    def test_restart_sidecars_recovers_from_unresolvable_cmdline_tokens_and_respawns(self):
        """Verifies sidecar matching survives overlong cmdline tokens and respawns cleanly."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            gerrit_sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            gerrit_sidecar_dir.mkdir(parents=True)
            (gerrit_sidecar_dir / "server.py").write_text("# old\n", encoding="utf-8")

            fake_proc = root / "proc"
            overlong_segment = b"a" * 300
            (fake_proc / "424242").mkdir(parents=True)
            os.symlink(gerrit_sidecar_dir, fake_proc / "424242" / "cwd")
            (fake_proc / "999999").mkdir(parents=True)
            os.symlink(root, fake_proc / "999999" / "cwd")
            (fake_proc / "888888").mkdir(parents=True)
            os.symlink(root, fake_proc / "888888" / "cwd")
            (fake_proc / "888888" / "cmdline").write_bytes(
                b"python3\x00/" + overlong_segment + b"/server.py\x00"
            )
            (fake_proc / "777777").mkdir(parents=True)
            os.symlink(root, fake_proc / "777777" / "cwd")
            sidecar_script = str(gerrit_sidecar_dir / "server.py").encode("utf-8")
            (fake_proc / "777777" / "cmdline").write_bytes(
                b"python3\x00/" + overlong_segment + b"/server.py\x00" + sidecar_script + b"\x00"
            )
            (fake_proc / "777777" / "environ").write_bytes(b"PATH=/usr/bin\x00")

            def _fake_kill(pid, sig):
                if sig == 0:
                    raise ProcessLookupError(pid)

            mock_kill = MagicMock(side_effect=_fake_kill)
            mock_popen = MagicMock()
            restarted = restart_running_harness_sidecars(
                plugin_dir,
                proc_root=fake_proc,
                kill_fn=mock_kill,
                popen_fn=mock_popen,
                sleep_fn=lambda _: None,
            )
            signaled_pids = sorted(
                c.args[0] for c in mock_kill.call_args_list if c.args[1] == signal.SIGTERM
            )
            self.assertEqual(sorted(restarted), [424242, 777777])
            self.assertEqual(signaled_pids, [424242, 777777])
            mock_popen.assert_called_once()
            spawn_cmd = mock_popen.call_args.args[0]
            spawn_kwargs = mock_popen.call_args.kwargs
            self.assertEqual(spawn_cmd[0], "python3")
            self.assertEqual(spawn_cmd[-1], str(gerrit_sidecar_dir / "server.py"))
            self.assertEqual(spawn_kwargs["cwd"], str(root))
            self.assertTrue(spawn_kwargs["start_new_session"])

    def test_restart_sidecars_skips_externally_managed_and_respawns_shared_cwd(self):
        """Verifies host-managed sidecars are never killed and do not block sibling respawn."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins_中文_🚀" / "aemu-harness"
            sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            sidecar_dir.mkdir(parents=True)
            sidecar_script = str(sidecar_dir / "server.py").encode("utf-8")

            fake_proc = root / "proc"
            (fake_proc / "666666").mkdir(parents=True)
            os.symlink(sidecar_dir, fake_proc / "666666" / "cwd")
            (fake_proc / "666666" / "cmdline").write_bytes(
                b"python3\x00" + sidecar_script + b"\x00"
            )
            (fake_proc / "666666" / "environ").write_bytes(
                b"ANTIGRAVITY_SIDECAR_WEB_PORT=8080\x00"
            )
            (fake_proc / "555555").mkdir(parents=True)
            os.symlink(sidecar_dir, fake_proc / "555555" / "cwd")
            (fake_proc / "555555" / "cmdline").write_bytes(
                b"python3\x00" + sidecar_script + b"\x00"
            )

            def _fake_kill(pid, sig):
                if sig == 0:
                    raise ProcessLookupError(pid)

            mock_kill = MagicMock(side_effect=_fake_kill)
            mock_popen = MagicMock()
            with patch.dict(os.environ, {"ANTIGRAVITY_SIDECAR_WEB_PORT": "9999"}):
                restarted = restart_running_harness_sidecars(
                    plugin_dir,
                    proc_root=fake_proc,
                    kill_fn=mock_kill,
                    popen_fn=mock_popen,
                    sleep_fn=lambda _: None,
                )
            signaled_pids = [
                c.args[0] for c in mock_kill.call_args_list if c.args[1] == signal.SIGTERM
            ]
            self.assertEqual(restarted, [555555])
            self.assertEqual(signaled_pids, [555555])
            mock_popen.assert_called_once()
            self.assertNotIn("ANTIGRAVITY_SIDECAR_WEB_PORT", mock_popen.call_args.kwargs["env"])

    def test_restart_sidecars_anchors_relative_cmdline_to_proc_cwd(self):
        """Verifies relative server.py tokens resolve against proc cwd, not installer cwd."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            sidecar_dir.mkdir(parents=True)
            (sidecar_dir / "server.py").write_text("# sidecar\n", encoding="utf-8")
            other_dir = root / "other_app"
            other_dir.mkdir()
            (other_dir / "server.py").write_text("# unrelated\n", encoding="utf-8")

            fake_proc = root / "proc"
            (fake_proc / "111111").mkdir(parents=True)
            os.symlink(other_dir, fake_proc / "111111" / "cwd")
            (fake_proc / "111111" / "cmdline").write_bytes(b"python3\x00server.py\x00")

            (fake_proc / "222222").mkdir(parents=True)
            os.symlink(plugin_dir, fake_proc / "222222" / "cwd")
            (fake_proc / "222222" / "cmdline").write_bytes(
                b"python3\x00sidecars/aemu_gerrit_ui/server.py\x00"
            )

            def _fake_kill(pid, sig):
                if sig == 0:
                    raise ProcessLookupError(pid)

            mock_kill = MagicMock(side_effect=_fake_kill)
            mock_popen = MagicMock()
            orig_cwd = os.getcwd()
            os.chdir(sidecar_dir)
            try:
                restarted = restart_running_harness_sidecars(
                    plugin_dir,
                    proc_root=fake_proc,
                    kill_fn=mock_kill,
                    popen_fn=mock_popen,
                    sleep_fn=lambda _: None,
                )
            finally:
                os.chdir(orig_cwd)

            signaled_pids = [
                c.args[0] for c in mock_kill.call_args_list if c.args[1] == signal.SIGTERM
            ]
            self.assertEqual(restarted, [222222])
            self.assertEqual(signaled_pids, [222222])
            mock_popen.assert_called_once()

    def test_restart_sidecars_skips_respawn_when_process_stays_alive(self):
        """Verifies respawn is skipped if old_pid never exits after SIGTERM polling."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            sidecar_dir.mkdir(parents=True)
            sidecar_script = str(sidecar_dir / "server.py").encode("utf-8")

            fake_proc = root / "proc"
            (fake_proc / "333333").mkdir(parents=True)
            os.symlink(sidecar_dir, fake_proc / "333333" / "cwd")
            (fake_proc / "333333" / "cmdline").write_bytes(
                b"python3\x00" + sidecar_script + b"\x00"
            )

            mock_kill = MagicMock(return_value=None)
            mock_popen = MagicMock()
            restarted = restart_running_harness_sidecars(
                plugin_dir,
                proc_root=fake_proc,
                kill_fn=mock_kill,
                popen_fn=mock_popen,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(restarted, [333333])
            mock_popen.assert_not_called()

    def test_restart_sidecars_skips_duplicate_when_surviving_pid_matches(self):
        """Verifies a surviving signaled PID suppresses respawning an exited duplicate."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            sidecar_dir.mkdir(parents=True)
            sidecar_script = str(sidecar_dir / "server.py").encode("utf-8")

            fake_proc = root / "proc"
            for pid_str in ("444444", "555555"):
                (fake_proc / pid_str).mkdir(parents=True)
                os.symlink(sidecar_dir, fake_proc / pid_str / "cwd")
                (fake_proc / pid_str / "cmdline").write_bytes(
                    b"python3\x00" + sidecar_script + b"\x00"
                )

            def _fake_kill(pid, sig):
                if sig == 0 and pid == 444444:
                    raise ProcessLookupError(pid)

            mock_kill = MagicMock(side_effect=_fake_kill)
            mock_popen = MagicMock()
            restarted = restart_running_harness_sidecars(
                plugin_dir,
                proc_root=fake_proc,
                kill_fn=mock_kill,
                popen_fn=mock_popen,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(sorted(restarted), [444444, 555555])
            mock_popen.assert_not_called()

    def test_restart_sidecars_skips_respawn_when_kill_probe_raises_eperm(self):
        """Verifies EPERM from kill(pid, 0) is treated as alive and skips respawn."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            sidecar_dir.mkdir(parents=True)
            sidecar_script = str(sidecar_dir / "server.py").encode("utf-8")

            fake_proc = root / "proc"
            (fake_proc / "333333").mkdir(parents=True)
            os.symlink(sidecar_dir, fake_proc / "333333" / "cwd")
            (fake_proc / "333333" / "cmdline").write_bytes(
                b"python3\x00" + sidecar_script + b"\x00"
            )

            def _eperm_probe(_pid, sig):
                if sig == 0:
                    raise PermissionError(errno.EPERM, "Operation not permitted")

            mock_popen = MagicMock()
            restarted = restart_running_harness_sidecars(
                plugin_dir,
                proc_root=fake_proc,
                kill_fn=_eperm_probe,
                popen_fn=mock_popen,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(restarted, [333333])
            mock_popen.assert_not_called()

    def test_restart_sidecars_skips_respawn_when_kill_probe_raises_non_esrch_oserror(self):
        """Verifies non-ESRCH OSError from kill(pid, 0) fails closed and skips respawn."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            sidecar_dir.mkdir(parents=True)
            sidecar_script = str(sidecar_dir / "server.py").encode("utf-8")

            fake_proc = root / "proc"
            (fake_proc / "333333").mkdir(parents=True)
            os.symlink(sidecar_dir, fake_proc / "333333" / "cwd")
            (fake_proc / "333333" / "cmdline").write_bytes(
                b"python3\x00" + sidecar_script + b"\x00"
            )

            def _einval_probe(_pid, sig):
                if sig == 0:
                    raise OSError(errno.EINVAL, "Invalid argument")

            mock_popen = MagicMock()
            restarted = restart_running_harness_sidecars(
                plugin_dir,
                proc_root=fake_proc,
                kill_fn=_einval_probe,
                popen_fn=mock_popen,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(restarted, [333333])
            mock_popen.assert_not_called()

    def test_restart_sidecars_respawns_direct_child_after_sigterm(self):
        """Verifies a direct-child sidecar that becomes a zombie after SIGTERM still respawns."""
        if (
            not can_create_symlinks()
            or not hasattr(os, "waitpid")
            or not hasattr(os, "WNOHANG")
        ):
            self.skipTest("Requires POSIX waitpid and symlink support")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            sidecar_dir.mkdir(parents=True)
            sidecar_script = str(sidecar_dir / "server.py").encode("utf-8")

            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import time; print('ready', flush=True); time.sleep(60)",
                ],
                stdout=subprocess.PIPE,
            )
            try:
                assert proc.stdout is not None
                self.assertEqual(proc.stdout.readline(), b"ready\n")
                fake_proc = root / "proc"
                pid_dir = fake_proc / str(proc.pid)
                pid_dir.mkdir(parents=True)
                os.symlink(sidecar_dir, pid_dir / "cwd")
                (pid_dir / "cmdline").write_bytes(
                    b"python3\x00" + sidecar_script + b"\x00"
                )

                mock_popen = MagicMock()
                restarted = restart_running_harness_sidecars(
                    plugin_dir,
                    proc_root=fake_proc,
                    popen_fn=mock_popen,
                )
                self.assertEqual(restarted, [proc.pid])
                mock_popen.assert_called_once()
            finally:
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    def test_refresh_installed_harness_plugin_delegates_sidecar_restart(self):
        """Verifies refresh_installed_harness_plugin installs bundle and restarts sidecars."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            plugin_dir.mkdir(parents=True)
            with patch(
                "install.sidecar_restart.restart_running_harness_sidecars",
                return_value=[424242],
            ):
                report = refresh_installed_harness_plugin(
                    str(root / "bin" / "emu-dev-cli"),
                    release_dir=str(root / "release"),
                    target_plugin_dir=plugin_dir,
                )
            self.assertTrue(report["installed"])
            self.assertEqual(report["restarted_sidecar_pids"], [424242])

    def _register_import_state_cleanup(self) -> str:
        prefix = "_emu_dev_cli_source_install_"
        orig_sys_path = list(sys.path)
        orig_install_path = list(install.__path__)
        orig_mods = {k: v for k, v in sys.modules.items() if k.startswith(prefix)}

        def _restore_import_state():
            sys.path[:] = orig_sys_path
            install.__path__[:] = orig_install_path
            for key in [k for k in sys.modules if k.startswith(prefix)]:
                sys.modules.pop(key, None)
            sys.modules.update(orig_mods)

        self.addCleanup(_restore_import_state)
        return prefix

    def _isolate_home_outside_tmpdir(self) -> None:
        """Points `HOME`/`USERPROFILE` at a sibling temp dir so test temp roots stay unmanaged."""
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env_patch = patch.dict(os.environ, {"HOME": home.name, "USERPROFILE": home.name})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_resolve_installer_hooks_loads_real_installer_with_legacy_workspace(self):
        """Verifies real installer.py + env_setup.py load with exact lib.workspace parity."""
        prefix = self._register_import_state_cleanup()
        legacy_ws = types.ModuleType("lib.workspace")
        legacy_ws.WorkspacePathResolver = WorkspacePathResolver
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            src_install = Path(SRC_DIR) / "install"
            dst_src = root / "hardware/google/aemu/tools/emu-dev-cli/src"
            dst_install = dst_src / "install"
            dst_install.mkdir(parents=True, exist_ok=True)
            (dst_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
            for src_file in src_install.glob("*.py"):
                shutil.copy2(src_file, dst_install / src_file.name)
            env_patch = {
                "HOME": str(root),
                "USERPROFILE": str(root),
                "LOCALAPPDATA": str(root / "local_appdata"),
            }
            with patch.dict(sys.modules, {"lib.workspace": legacy_ws}), patch.dict(
                os.environ, env_patch
            ), patch("lib.bazel.BazelRunner.query_artifacts", return_value=[]):
                wrapper_fn, skill_fn = _resolve_installer_hooks(str(root))
                self.assertTrue(
                    wrapper_fn.__module__.startswith("_emu_dev_cli_source_installer")
                )
                self.assertTrue(skill_fn.__module__.startswith(prefix))
                fresh_env = sys.modules[skill_fn.__module__]
                self.assertEqual(fresh_env.EMU_DEV_CLI_REPO_RELPATH, EMU_DEV_CLI_REPO_RELPATH)
                self.assertEqual(
                    fresh_env.get_default_release_dir(is_windows=False),
                    get_default_release_dir(is_windows=False),
                )
                self.assertEqual(
                    fresh_env.get_default_release_dir(is_windows=True),
                    get_default_release_dir(is_windows=True),
                )
                with patch.dict(os.environ, {"LOCALAPPDATA": ""}):
                    empty_env_dir = fresh_env.get_default_release_dir(is_windows=True)
                    self.assertEqual(empty_env_dir, get_default_release_dir(is_windows=True))
                    self.assertTrue(empty_env_dir.is_absolute())
                fake_bin = root / "fake_bin"
                fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                wrapper_fn(
                    str(fake_bin),
                    str(root / "bin" / "emu-dev-cli"),
                    source_dir=str(root),
                    refresh_plugin=False,
                )
                expected_release = get_default_release_dir(
                    is_windows=platform.system().lower() == "windows"
                )
                self.assertTrue((expected_release / "lib" / "__main__.py").is_file())

    def test_resolve_installer_hooks_reloads_fresh_install_submodules(self):
        """Verifies _resolve_installer_hooks loads fresh sibling modules over sys.modules."""
        self.assertIn("install.env_setup", sys.modules)
        self._register_import_state_cleanup()
        self._isolate_home_outside_tmpdir()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            src_install = Path(SRC_DIR) / "install"
            dst_install = root / "hardware/google/aemu/tools/emu-dev-cli/src/install"
            dst_install.mkdir(parents=True, exist_ok=True)
            for src_file in src_install.glob("*.py"):
                shutil.copy2(src_file, dst_install / src_file.name)
            release_root = str(root / "release")
            (dst_install / "env_setup.py").write_text(
                textwrap.dedent(f"""\
                    from pathlib import Path
                    EMU_DEV_CLI_REPO_RELPATH = (
                        "hardware", "google", "aemu", "tools", "emu-dev-cli"
                    )
                    def get_default_release_dir(is_windows=None):
                        return Path({release_root!r})
                    def default_user_release_dir(target_identity=None):
                        return Path({release_root!r})
                    def get_release_package_directory(dest_path, target_identity=None):
                        return {release_root!r}
                    def resolve_source_directory(source_dir=None):
                        return source_dir or {release_root!r}
                    def resolve_launcher_binary(): return "/tmp/fresh"
                    def detect_default_install_path(): return "/tmp/fresh"
                    def get_fallback_install_path(): return "/tmp/fallback"
                    def install_skill(source_dir=None): return ["fresh_sibling_skill"]
                    def print_path_instructions(path): pass
                """),
                encoding="utf-8",
            )
            wrapper_fn, skill_fn = _resolve_installer_hooks(str(root))
            self.assertEqual(skill_fn(), ["fresh_sibling_skill"])
            self.assertIn("install.release_copy", sys.modules)
            marker_file = root / "release_copy_marker.txt"
            (dst_install / "release_copy.py").write_text(
                textwrap.dedent(f"""\
                    from pathlib import Path
                    def is_same_file_target(src, dst): return False
                    def safe_copy2(src, dst): pass
                    def safe_unlink(path): pass
                    def copy_executable(src, dst): pass
                    def copy_src_to_release_lib(src_dir, release_lib_dir):
                        Path({str(marker_file)!r}).write_text("fresh_release_copy")
                    def stage_auxiliary_binary(*args, **kwargs): pass
                    def stage_launcher_runfiles(built_bin, release_lib_dir): pass
                """),
                encoding="utf-8",
            )
            wrapper_fn, _ = _resolve_installer_hooks(str(root))
            fake_src = root / "fake_src"
            fake_bin = root / "fake_bin"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            with patch("lib.bazel.BazelRunner.query_artifacts", return_value=[]):
                wrapper_fn(
                    str(fake_bin),
                    str(root / "dest/emu-dev-cli"),
                    source_dir=str(fake_src),
                    refresh_plugin=False,
                )
            self.assertEqual(marker_file.read_text(encoding="utf-8"), "fresh_release_copy")

    def test_run_install_cmd_preserves_harness_report_on_restart_error(self):
        """Verifies run_install_cmd preserves plugin metadata if sidecar restart raises."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            plugin_dir = root / "fake_plugin"
            mod_dir = release_dir / "lib" / "install"
            mod_dir.mkdir(parents=True)
            (mod_dir / "plugin_bundle_installer.py").write_text(
                "from pathlib import Path\n"
                "def get_default_plugin_dest_dir(home_dir=None):\n"
                f"    return Path({str(plugin_dir)!r})\n"
                "def install_harness_plugin(**kwargs):\n"
                f"    return {{'installed': True, 'plugin_dir': {str(plugin_dir)!r}}}\n",
                encoding="utf-8",
            )
            args = argparse.Namespace(path=str(root / "bin/emu-dev-cli"), json=True)
            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(release_dir),
            ), patch(
                "install.installer.install_launcher_wrapper"
            ) as mock_wrapper, patch(
                "install.installer.install_skill", return_value=[]
            ), patch("install.installer.ensure_codesearch_urls_config"), patch(
                "install.installer.get_all_source_directories", return_value=[]
            ), patch(
                "install.sidecar_restart.restart_running_harness_sidecars",
                side_effect=RuntimeError("restart failed"),
            ) as mock_restart:
                res = run_install_cmd(args)
            mock_restart.assert_called_once()
            self.assertEqual(mock_restart.call_args.args, (plugin_dir,))
            mock_wrapper.assert_called_once()
            self.assertFalse(mock_wrapper.call_args.kwargs["refresh_plugin"])
            report = res.data["harness_plugin"]
            self.assertTrue(report.get("installed"))
            self.assertEqual(report.get("plugin_dir"), str(plugin_dir))

    def test_env_setup_honors_sudo_identity_and_user_fs_fallback(self):
        """Verifies env_setup routes default identity and OSError fallback through user_fs."""
        from install.user_home_fs import (
            PosixDirFdUserFs,
            TargetUserIdentity,
            WindowsStandardUserFs,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            alice_home = root / "alice"
            alice_home.mkdir()
            if hasattr(os, "geteuid") and sys.platform != "win32":
                alice_ident = TargetUserIdentity(
                    os.geteuid(), os.getegid(), "alice", alice_home, True, "linux"
                )
                ufs = PosixDirFdUserFs(alice_ident, allow_sticky_tmp_parent=True)
            else:
                alice_ident = TargetUserIdentity(
                    0, 0, "alice", alice_home, False, "win32"
                )
                ufs = WindowsStandardUserFs(alice_ident)

            # Calling get_release_package_directory() with no explicit identity still
            # resolves via resolve_target_user_identity (honoring SUDO_UID).
            with patch.dict(
                install.env_setup._FS_OPS,
                {"resolve_target_user_identity": lambda: alice_ident},
            ), patch("install.env_setup.platform.system", return_value="Linux"):
                rel = installer_mod.get_release_package_directory("/usr/local/bin/emu-dev-cli")
                self.assertTrue(Path(rel).is_relative_to(alice_home))

            # When ~/.android/bin creation fails with OSError and only user_fs is passed,
            # detect_default_install_path falls back inside user_fs.identity.home_dir.
            calls: list[str] = []

            def _fail_first_then_ok(path, _ufs=None):
                calls.append(str(path))
                if len(calls) == 1:
                    raise OSError("readonly .android")
                os.makedirs(path, exist_ok=True)

            with patch.dict(
                install.env_setup._FS_OPS,
                {"ensure_managed_dir": _fail_first_then_ok},
            ), patch("install.env_setup.platform.system", return_value="Linux"):
                chosen = installer_mod.detect_default_install_path(user_fs=ufs)
            self.assertEqual(
                Path(chosen), alice_home / ".local" / "bin" / "emu-dev-cli"
            )

    def test_resolve_launcher_binary_and_windows_default_release_skill_paths(self):
        """Verifies resolve_launcher_binary normalization and Windows/Unicode skill discovery."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            uni_dir = root / "rel_测试_🚀"
            uni_dir.mkdir()
            cc_bin = uni_dir / "emu-dev-cli"
            cc_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            runfiles_backend = str(
                uni_dir / "emu-dev-cli-backend.runfiles" / "_main" / "src" / "__main__.py"
            )
            with patch.dict(
                os.environ, {"EMU_DEV_CLI_LAUNCHER_EXE": runfiles_backend}
            ):
                self.assertEqual(
                    installer_mod.resolve_launcher_binary(), str(cc_bin)
                )

            missing_cc = str(root / "only" / "emu-dev-cli-backend")
            with patch.dict(os.environ, {"EMU_DEV_CLI_LAUNCHER_EXE": ""}), patch.object(
                sys, "argv", [missing_cc]
            ):
                self.assertEqual(
                    install.env_setup.resolve_launcher_binary(),
                    os.path.normpath(missing_cc),
                )

            win_appdata = root / "appdata_中文_🚀"
            win_skill_dir = win_appdata / "Google" / "EmuDevCLI" / "lib" / "skills"
            win_skill_dir.mkdir(parents=True)
            win_skill = win_skill_dir / "SKILL.md"
            win_skill.write_text("# Windows Skill 中文\n", encoding="utf-8")
            with patch("install.env_setup.platform.system", return_value="Windows"), patch.dict(
                os.environ, {"LOCALAPPDATA": str(win_appdata)}
            ), patch.object(
                WorkspacePathResolver, "find_file", return_value=None
            ):
                cands = install.env_setup._candidate_skill_paths(None)
                self.assertIn(str(win_skill), cands)

    def test_stage_auxiliary_binary_replaces_readonly_runfiles_and_symlinks(self):
        """Verifies staging replaces read-only runfiles without chmodding symlink targets."""
        allow_symlinks = can_create_symlinks()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            outside = root / "outside.txt"
            outside.write_text("keep", encoding="utf-8")
            os.chmod(outside, 0o444)

            release_lib = root / "release_lib"
            old_rf = release_lib / "bin" / "advisor.runfiles"
            old_sub = old_rf / "sub"
            old_sub.mkdir(parents=True)
            (old_sub / "stale.txt").write_text("old", encoding="utf-8")
            if allow_symlinks:
                os.symlink(outside, old_sub / "ext_link")
            os.chmod(old_sub / "stale.txt", 0o444)
            os.chmod(old_sub, 0o555)

            locked_000 = old_rf / "locked_000"
            locked_000.mkdir()
            (locked_000 / "secret.txt").write_text("old", encoding="utf-8")
            os.chmod(locked_000, 0o000)

            nested_444 = old_rf / "nested_444"
            (nested_444 / "inner").mkdir(parents=True)
            (nested_444 / "inner" / "leaf.txt").write_text("old", encoding="utf-8")
            os.chmod(nested_444 / "inner", 0o555)
            os.chmod(nested_444, 0o444)

            src_bin = root / "src_bin" / "advisor"
            src_rf = root / "src_bin" / "advisor.runfiles"
            src_rf.mkdir(parents=True)
            src_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            (src_rf / "fresh.txt").write_text("new", encoding="utf-8")

            def _restore_modes():
                for p in (nested_444, nested_444 / "inner", locked_000, old_sub):
                    if p.exists():
                        os.chmod(p, 0o700)
                os.chmod(outside, 0o600)

            outside_mode = None
            try:
                stage_auxiliary_binary(
                    str(src_bin), str(release_lib), "advisor", copy_runfiles=True
                )
                if allow_symlinks:
                    outside_mode = stat.S_IMODE(os.stat(outside).st_mode)
            finally:
                _restore_modes()

            self.assertEqual((old_rf / "fresh.txt").read_text(encoding="utf-8"), "new")
            self.assertFalse(old_sub.exists())
            self.assertFalse(locked_000.exists())
            self.assertFalse(nested_444.exists())
            self.assertEqual(
                (release_lib / "bin" / "advisor").read_text(encoding="utf-8"),
                "#!/bin/sh\necho ok\n",
            )
            if allow_symlinks:
                self.assertEqual(outside_mode, 0o444)
                self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def test_copy_executable_and_in_place_runfiles_preserve_same_file(self):
        """Verifies copying a binary or staging runfiles onto itself preserves contents."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_lib = root / "release_lib"
            bin_dir = release_lib / "bin"
            rf_dir = bin_dir / "advisor.runfiles"
            rf_dir.mkdir(parents=True)
            staged_bin = bin_dir / "advisor"
            staged_bin.write_text("#!/bin/sh\necho live\n", encoding="utf-8")
            (rf_dir / "data.txt").write_text("keep_rf", encoding="utf-8")

            copy_executable(str(staged_bin), str(staged_bin))
            stage_auxiliary_binary(
                str(staged_bin), str(release_lib), "advisor", copy_runfiles=True
            )

            self.assertEqual(staged_bin.read_text(encoding="utf-8"), "#!/bin/sh\necho live\n")
            if platform.system().lower() != "windows":
                self.assertEqual(stat.S_IMODE(os.stat(staged_bin).st_mode), 0o755)
            self.assertEqual((rf_dir / "data.txt").read_text(encoding="utf-8"), "keep_rf")

    def test_safe_copy2_preserves_symlinked_parent_and_src_symlink_aliases(self):
        """Verifies safe_copy2 is a no-op when src and dst alias the same inode or target."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            alias_dir = root / "alias_bin"
            os.symlink(bin_dir, alias_dir)

            target_file = root / "real_target.txt"
            target_file.write_text("target_body", encoding="utf-8")
            link_entry = bin_dir / "linked_entry"
            os.symlink(target_file, link_entry)

            safe_copy2(str(link_entry), str(alias_dir / "linked_entry"))
            safe_copy2(str(link_entry), str(target_file))

            self.assertTrue(link_entry.is_symlink())
            self.assertEqual(target_file.read_text(encoding="utf-8"), "target_body")

    def test_safe_copy2_materializes_symlink_destination_without_clobbering_src(self):
        """Verifies safe_copy2 replaces a dst symlink pointing at src with a regular file."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            src_file = root / "real_target.txt"
            src_file.write_text("target_body", encoding="utf-8")
            dst_link = root / "materialize_dst"
            os.symlink(src_file, dst_link)

            safe_copy2(str(src_file), str(dst_link))

            self.assertFalse(dst_link.is_symlink())
            self.assertEqual(dst_link.read_text(encoding="utf-8"), "target_body")
            self.assertEqual(src_file.read_text(encoding="utf-8"), "target_body")

    def test_link_launcher_destination_preserves_symlinked_parent_alias(self):
        """Verifies install_launcher_wrapper does not clobber release_bin via symlink alias."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        self._isolate_home_outside_tmpdir()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            release_dir.mkdir()
            bin_name = (
                "emu-dev-cli.exe" if platform.system().lower() == "windows" else "emu-dev-cli"
            )
            release_bin = release_dir / bin_name
            release_bin.write_text("compiled_launcher", encoding="utf-8")
            alias_dir = root / "release_alias"
            os.symlink(release_dir, alias_dir)
            fake_src = root / "fake_src"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('py')\n", encoding="utf-8")

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(release_dir),
            ), patch("install.installer.resolve_built_artifact", return_value=None):
                install_launcher_wrapper(
                    str(release_bin),
                    str(alias_dir / bin_name),
                    source_dir=str(fake_src),
                )

            self.assertFalse(release_bin.is_symlink())
            self.assertEqual(release_bin.read_text(encoding="utf-8"), "compiled_launcher")

    def test_install_launcher_with_sudo_skips_py_source_and_same_file_alias(self):
        """Verifies sudo install never overwrites release_bin with .py or symlink alias."""
        if platform.system().lower() == "windows":
            self.skipTest("sudo launcher install is POSIX-only")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            release_dir.mkdir()
            release_bin = release_dir / "emu-dev-cli"
            release_bin.write_text("compiled_launcher", encoding="utf-8")
            alias_dir = root / "release_alias"
            os.symlink(release_dir, alias_dir)
            fake_src = root / "fake_src"
            fake_src.mkdir()
            main_py = fake_src / "__main__.py"
            main_py.write_text("print('py')\n", encoding="utf-8")

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(release_dir),
            ), patch("install.installer.resolve_built_artifact", return_value=None), patch(
                "install.installer.subprocess.run"
            ) as mock_run:
                ok = install_launcher_with_sudo(
                    str(main_py),
                    str(alias_dir / "emu-dev-cli"),
                    source_dir=str(fake_src),
                )

            self.assertTrue(ok)
            mock_run.assert_not_called()
            self.assertFalse(release_bin.is_symlink())
            self.assertEqual(release_bin.read_text(encoding="utf-8"), "compiled_launcher")

    def test_install_launcher_with_sudo_skips_matching_symlink(self):
        """Verifies sudo install returns True without spawning sudo when symlink matches."""
        if platform.system().lower() == "windows":
            self.skipTest("sudo launcher install is POSIX-only")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            release_dir.mkdir()
            built_bin = root / "fresh_launcher"
            built_bin.write_text("compiled", encoding="utf-8")
            fake_src = root / "fake_src"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
            matching = root / "matching_link"
            os.symlink(release_dir / "emu-dev-cli", matching)

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(release_dir),
            ), patch("install.installer.resolve_built_artifact", return_value=None), patch(
                "install.installer.subprocess.run"
            ) as mock_run:
                ok = install_launcher_with_sudo(
                    str(built_bin),
                    str(matching),
                    source_dir=str(fake_src),
                    refresh_plugin=False,
                )

            self.assertTrue(ok)
            mock_run.assert_not_called()

    def test_install_launcher_with_sudo_creates_parent_dir_and_copies_binary(self):
        """Verifies sudo install copies compiled binary and runs mkdir -p + ln -sfn."""
        if platform.system().lower() == "windows":
            self.skipTest("sudo launcher install is POSIX-only")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            fresh_bin = root / "fresh_launcher"
            fresh_bin.write_text("fresh_compiled", encoding="utf-8")
            fake_src = root / "fake_src"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('py')\n", encoding="utf-8")
            dest_path = root / "new_dest_dir" / "emu-dev-cli"
            ok_proc = subprocess.CompletedProcess(["sudo"], 0)

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(release_dir),
            ), patch("install.installer.resolve_built_artifact", return_value=None), patch(
                "install.installer.subprocess.run", return_value=ok_proc
            ) as mock_run:
                ok = install_launcher_with_sudo(
                    str(fresh_bin), str(dest_path), source_dir=str(fake_src)
                )

            self.assertTrue(ok)
            release_bin = release_dir / "emu-dev-cli"
            self.assertEqual(release_bin.read_text(encoding="utf-8"), "fresh_compiled")
            sudo_argv = mock_run.call_args.args[0]
            self.assertEqual(sudo_argv[:3], ["sudo", "sh", "-c"])
            self.assertIn(f"mkdir -p {dest_path.parent}", sudo_argv[3])
            self.assertIn("ln -sfn ", sudo_argv[3])
            self.assertIn(f"rm -f {dest_path} && cp ", sudo_argv[3])
            self.assertIn(str(release_bin), sudo_argv[3])
            self.assertIn(str(dest_path), sudo_argv[3])

    def test_install_launcher_with_sudo_returns_false_on_nonzero_exit_or_missing_sudo(self):
        """Verifies sudo install returns False when sudo exits non-zero or is absent."""
        if platform.system().lower() == "windows":
            self.skipTest("sudo launcher install is POSIX-only")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            fresh_bin = root / "fresh_launcher"
            fresh_bin.write_text("fresh_compiled", encoding="utf-8")
            fake_src = root / "fake_src"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('py')\n", encoding="utf-8")
            dest = str(root / "dest" / "emu-dev-cli")
            fail_proc = subprocess.CompletedProcess(["sudo"], 1)

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(release_dir),
            ), patch("install.installer.resolve_built_artifact", return_value=None):
                with patch("install.installer.subprocess.run", return_value=fail_proc):
                    self.assertFalse(
                        install_launcher_with_sudo(
                            str(fresh_bin), dest, source_dir=str(fake_src)
                        )
                    )
                with patch(
                    "install.installer.subprocess.run",
                    side_effect=FileNotFoundError("sudo"),
                ):
                    self.assertFalse(
                        install_launcher_with_sudo(
                            str(fresh_bin), dest, source_dir=str(fake_src)
                        )
                    )

    def test_refresh_installed_harness_plugin_skips_restart_when_installed_false(self):
        """Verifies plugin refresh skips restarting sidecars when install reports False."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            plugin_dir = root / "plugins" / "aemu-harness"
            plugin_dir.mkdir(parents=True)
            mod_dir = release_dir / "lib" / "install"
            mod_dir.mkdir(parents=True)
            (mod_dir / "plugin_bundle_installer.py").write_text(
                "def install_harness_plugin(**kwargs):\n"
                "    return {'installed': False}\n",
                encoding="utf-8",
            )
            with patch(
                "install.sidecar_restart.restart_running_harness_sidecars"
            ) as mock_restart:
                report = refresh_installed_harness_plugin(
                    str(root / "bin" / "emu-dev-cli"),
                    release_dir=str(release_dir),
                    target_plugin_dir=plugin_dir,
                )
            self.assertEqual(report, {"installed": False})
            mock_restart.assert_not_called()

    def test_refresh_installed_harness_plugin_reports_loader_and_dest_dir_failures(self):
        """Verifies plugin refresh reports loader and dest-dir lookup errors as installed=False."""
        broken_installers = (
            (
                "broken_loader",
                "raise ImportError('broken release')\n",
                "ImportError: broken release",
            ),
            (
                "broken_dest_dir",
                "def get_default_plugin_dest_dir(home_dir=None):\n"
                "    raise OSError('home unreadable')\n",
                "OSError: home unreadable",
            ),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            for release_name, installer_source, expected_error in broken_installers:
                mod_dir = root / release_name / "lib" / "install"
                mod_dir.mkdir(parents=True)
                (mod_dir / "plugin_bundle_installer.py").write_text(
                    installer_source, encoding="utf-8"
                )
                with patch(
                    "install.sidecar_restart.restart_running_harness_sidecars"
                ) as mock_restart:
                    report = refresh_installed_harness_plugin(
                        str(root / "bin" / "emu-dev-cli"),
                        release_dir=str(root / release_name),
                    )
                self.assertEqual(
                    report,
                    {"installed": False, "refreshed": False, "error": expected_error},
                )
                mock_restart.assert_not_called()

    def test_install_launcher_wrapper_keeps_matching_symlink_and_rejects_stale_locked(self):
        """Verifies matching symlink no-ops without unlink and locked stale symlink raises."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        self._isolate_home_outside_tmpdir()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            release_dir.mkdir()
            bin_name = (
                "emu-dev-cli.exe" if platform.system().lower() == "windows" else "emu-dev-cli"
            )
            release_bin = release_dir / bin_name
            release_bin.write_text("bin_v2", encoding="utf-8")
            other_bin = root / "other_bin"
            other_bin.write_text("old_target", encoding="utf-8")
            fake_src = root / "fake_src"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")

            locked_dir = root / "locked_bin"
            locked_dir.mkdir()
            matching_link = locked_dir / bin_name
            os.symlink(release_bin, matching_link)
            stale_link = locked_dir / "stale-cli"
            os.symlink(other_bin, stale_link)

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(release_dir),
            ), patch("install.installer.resolve_built_artifact", return_value=None), patch(
                "install.release_copy.safe_unlink", side_effect=lambda _p: None
            ):
                install_launcher_wrapper(
                    str(release_bin), str(matching_link), source_dir=str(fake_src)
                )
                with self.assertRaises(PermissionError):
                    install_launcher_wrapper(
                        str(release_bin), str(stale_link), source_dir=str(fake_src)
                    )

            self.assertEqual(other_bin.read_text(encoding="utf-8"), "old_target")

    def test_install_launcher_symlink_eperm_winerror_fallback_and_eacces_raise(self):
        """Verifies EPERM/WinError-1314 copy fallback vs EACCES/WinError-5 propagation."""
        class _WinPrivilegeError(PermissionError):
            winerror = 1314

        class _WinAccessDeniedError(PermissionError):
            winerror = 5

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            release_dir.mkdir()
            built_bin = root / "fresh_launcher"
            built_bin.write_text("compiled", encoding="utf-8")
            fake_src = root / "fake_src"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
            dest_eperm = root / "dest_eperm"
            dest_win1314 = root / "dest_win1314"
            dest_eacces = root / "dest_eacces"
            dest_win5 = root / "dest_win5"

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(release_dir),
            ), patch("install.installer.resolve_built_artifact", return_value=None):
                with patch(
                    "install.installer.os.symlink",
                    side_effect=PermissionError(errno.EPERM, "Operation not permitted"),
                ):
                    install_launcher_wrapper(
                        str(built_bin),
                        str(dest_eperm),
                        source_dir=str(fake_src),
                        refresh_plugin=False,
                    )
                self.assertEqual(dest_eperm.read_text(encoding="utf-8"), "compiled")
                if platform.system().lower() != "windows":
                    self.assertEqual(stat.S_IMODE(os.stat(dest_eperm).st_mode), 0o755)

                with patch(
                    "install.installer.os.symlink",
                    side_effect=_WinPrivilegeError(errno.EACCES, "privilege not held"),
                ):
                    install_launcher_wrapper(
                        str(built_bin),
                        str(dest_win1314),
                        source_dir=str(fake_src),
                        refresh_plugin=False,
                    )
                self.assertEqual(dest_win1314.read_text(encoding="utf-8"), "compiled")

                with patch(
                    "install.installer.os.symlink",
                    side_effect=PermissionError(errno.EACCES, "Permission denied"),
                ), self.assertRaises(PermissionError):
                    install_launcher_wrapper(
                        str(built_bin),
                        str(dest_eacces),
                        source_dir=str(fake_src),
                        refresh_plugin=False,
                    )

                with patch(
                    "install.installer.os.symlink",
                    side_effect=_WinAccessDeniedError(errno.EACCES, "Access is denied"),
                ), self.assertRaises(PermissionError):
                    install_launcher_wrapper(
                        str(built_bin),
                        str(dest_win5),
                        source_dir=str(fake_src),
                        refresh_plugin=False,
                    )

    def test_install_launcher_rejects_existing_directory_and_fallback_uses_sudo(self):
        """Verifies directory dest_path raises IsADirectoryError without sudo escalation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            release_dir = root / "release"
            release_dir.mkdir()
            built_bin = root / "fresh_launcher"
            built_bin.write_text("compiled", encoding="utf-8")
            fake_src = root / "fake_src"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
            existing_dir = root / "bin_dir"
            existing_dir.mkdir()

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(release_dir),
            ), patch(
                "install.installer.resolve_source_directory",
                return_value=str(fake_src),
            ), patch(
                "install.installer._resolve_version_source_dir",
                return_value=str(fake_src),
            ), patch("install.installer.write_installed_version"), patch(
                "install.installer.resolve_built_artifact", return_value=None
            ), patch("install.installer.subprocess.run") as mock_sudo:
                trailing_dir = str(root / "new_bin_dir") + os.sep
                for bad_dest in (str(existing_dir), trailing_dir):
                    with self.assertRaises(IsADirectoryError):
                        installer_mod._install_launcher_with_fallback(
                            str(built_bin), bad_dest
                        )
                    self.assertFalse(
                        installer_mod._sudo_link_launcher(str(built_bin), bad_dest)
                    )
                self.assertFalse((root / "new_bin_dir").exists())
            mock_sudo.assert_not_called()

            fallback_dest = str(root / "fallback" / "emu-dev-cli")
            with patch(
                "install.installer.install_launcher_wrapper",
                side_effect=[PermissionError("denied"), None],
            ) as mock_wrap, patch(
                "install.installer.install_launcher_with_sudo", return_value=False
            ) as mock_sudo_install, patch(
                "install.installer.get_fallback_install_path", return_value=fallback_dest
            ):
                chosen = installer_mod._install_launcher_with_fallback(
                    str(built_bin), "/usr/local/bin/emu-dev-cli"
                )
            self.assertEqual(chosen, fallback_dest)
            mock_sudo_install.assert_called_once()
            self.assertEqual(mock_wrap.call_count, 2)

    def test_user_fs_only_launcher_containment_atomic_failure_and_plugin_error_report(self):
        """Verifies user_fs-only identity routing, atomic managed link preservation, and refresh errors."""
        from install.user_home_fs import (
            PosixDirFdUserFs,
            TargetUserIdentity,
            WindowsStandardUserFs,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            alice_home = root / "alice"
            alice_home.mkdir()
            if hasattr(os, "geteuid") and sys.platform != "win32":
                alice_ident = TargetUserIdentity(
                    os.geteuid(), os.getegid(), "alice", alice_home, True, "linux"
                )
                ufs = PosixDirFdUserFs(alice_ident, allow_sticky_tmp_parent=True)
            else:
                alice_ident = TargetUserIdentity(
                    0, 0, "alice", alice_home, False, "win32"
                )
                ufs = WindowsStandardUserFs(alice_ident)

            built_bin = root / "fresh_launcher"
            built_bin.write_text("#!/bin/sh\necho v2\n", encoding="utf-8")
            fake_src = root / "fake_src"
            fake_src.mkdir()
            (fake_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
            dest_bin = alice_home / ".android" / "bin" / "emu-dev-cli"
            dest_bin.parent.mkdir(parents=True)
            dest_bin.write_text("old_launcher", encoding="utf-8")

            # Managed path must not pre-unlink dest_bin before safe_symlink; if safe_symlink
            # raises EACCES PermissionError, existing launcher remains intact.
            # Keep Windows LOCALAPPDATA inside alice_home so release staging stays contained.
            env_patch = {"LOCALAPPDATA": str(alice_home / "AppData" / "Local")}
            with patch.dict(os.environ, env_patch), patch(
                "install.installer.resolve_built_artifact", return_value=None
            ), patch.dict(
                installer_mod._STAGING_FS_OPS,
                {"safe_symlink": MagicMock(side_effect=PermissionError(errno.EACCES, "denied"))},
            ):
                with self.assertRaises(PermissionError):
                    install_launcher_wrapper(
                        str(built_bin),
                        str(dest_bin),
                        source_dir=str(fake_src),
                        user_fs=ufs,
                        refresh_plugin=False,
                    )
                expected_rel = Path(
                    installer_mod.get_release_package_directory(
                        str(dest_bin), target_identity=alice_ident
                    )
                )
            self.assertEqual(dest_bin.read_text(encoding="utf-8"), "old_launcher")
            # Release tree was staged under alice_home (from ufs.identity), not real $HOME.
            self.assertTrue(expected_rel.is_relative_to(alice_home))
            self.assertTrue((expected_rel / "lib" / "__main__.py").is_file())

            # refresh_installed_harness_plugin marks installed=False when install_harness_plugin raises.
            plugin_dir = alice_home / "plugins" / "aemu-harness"
            plugin_dir.mkdir(parents=True)
            rel_dir = root / "bad_plugin_release"
            mod_dir = rel_dir / "lib" / "install"
            mod_dir.mkdir(parents=True)
            (mod_dir / "plugin_bundle_installer.py").write_text(
                "def install_harness_plugin(**kwargs):\n"
                "    raise RuntimeError('corrupt manifest')\n",
                encoding="utf-8",
            )
            err_report = refresh_installed_harness_plugin(
                str(dest_bin),
                release_dir=str(rel_dir),
                target_plugin_dir=plugin_dir,
                user_fs=ufs,
            )
            self.assertIs(err_report["installed"], False)
            self.assertIs(err_report["refreshed"], False)
            self.assertIn("corrupt manifest", err_report["error"])

    def test_resolve_installer_hooks_tolerates_legacy_installer_fs_ops_and_sudo_refresh(self):
        """Verifies dynamic self-update works with baseline installer_fs_ops/runfiles and sudo refresh."""
        self._register_import_state_cleanup()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            src_install = Path(SRC_DIR) / "install"
            dst_install = root / "hardware/google/aemu/tools/emu-dev-cli/src/install"
            dst_install.mkdir(parents=True, exist_ok=True)
            for src_file in src_install.glob("*.py"):
                shutil.copy2(src_file, dst_install / src_file.name)

            # Simulate pre-refactor sys.modules exposing only the baseline 30a2c698 symbols.
            baseline_fs_ops = types.ModuleType("install.installer_fs_ops")
            for sym in (
                "collect_skill_candidates", "ensure_managed_dir", "is_managed_path",
                "proc_pid_matches_uid", "read_first_skill_content", "reconcile_plugin_asset",
                "resolve_session_user_fs", "safe_copy_file", "safe_symlink", "safe_write_text",
            ):
                setattr(baseline_fs_ops, sym, getattr(install.installer_fs_ops, sym))
            baseline_runfiles = types.ModuleType("install.installer_runfiles")
            for sym in (
                "copy_src_tree_to_release_lib", "extract_built_runfiles", "install_companion_binary",
            ):
                setattr(baseline_runfiles, sym, getattr(install.installer_runfiles, sym))

            with patch.dict(
                sys.modules,
                {
                    "install.installer_fs_ops": baseline_fs_ops,
                    "install.installer_runfiles": baseline_runfiles,
                },
            ):
                wrapper_fn, skill_fn = _resolve_installer_hooks(str(root))
            self.assertTrue(callable(wrapper_fn))
            self.assertTrue(callable(skill_fn))

            if platform.system().lower() != "windows":
                fake_src = root / "fake_src"
                fake_src.mkdir()
                (fake_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
                fresh_bin = root / "fresh_launcher"
                fresh_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                default_rel = root / "default_rel"
                dest = str(root / "sys_bin" / "emu-dev-cli")
                ok_proc = subprocess.CompletedProcess(["sudo"], 0)
                with patch(
                    "install.installer.get_release_package_directory", return_value=str(default_rel)
                ), patch(
                    "install.installer._default_user_release_dir", return_value=default_rel
                ), patch("install.installer.resolve_built_artifact", return_value=None), patch(
                    "install.installer.subprocess.run", return_value=ok_proc
                ), patch("install.installer.refresh_installed_harness_plugin") as mock_refresh:
                    self.assertTrue(
                        install_launcher_with_sudo(
                            str(fresh_bin), dest, source_dir=str(fake_src), refresh_plugin=False
                        )
                    )
                    mock_refresh.assert_not_called()
                    self.assertTrue(
                        install_launcher_with_sudo(
                            str(fresh_bin), dest, source_dir=str(fake_src), refresh_plugin=True
                        )
                    )
                    mock_refresh.assert_called_once()

    def test_safe_copy2_raises_permission_error_when_dst_symlink_remains(self):
        """Verifies safe_copy2 refuses to overwrite a symlink target if unlink fails."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            src_file = root / "src.txt"
            src_file.write_text("new_body", encoding="utf-8")
            target_file = root / "target.txt"
            target_file.write_text("old_target", encoding="utf-8")
            dst_link = root / "dst_link"
            os.symlink(target_file, dst_link)

            with patch("install.release_copy.safe_unlink", side_effect=lambda _p: None):
                with self.assertRaises(PermissionError):
                    safe_copy2(str(src_file), str(dst_link))

            self.assertEqual(target_file.read_text(encoding="utf-8"), "old_target")

    def test_safe_unlink_uses_rmdir_for_windows_dir_symlinks(self):
        """Verifies safe_unlink uses os.rmdir for live, broken, and .old Windows dir symlinks."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            target_dir = root / "bazel_py"
            target_dir.mkdir()
            (target_dir / "python.exe").write_text("py", encoding="utf-8")
            live_link = root / "live_runtime"
            broken_link = root / "broken_runtime"
            os.symlink(target_dir, live_link, target_is_directory=True)
            os.symlink(root / "missing_py", broken_link, target_is_directory=True)

            is_real_windows = platform.system().lower() == "windows"
            orig_lstat = os.lstat
            orig_rmdir = os.rmdir
            orig_unlink = os.unlink
            rmdir_calls: list[str] = []

            def _fake_lstat(path: str):
                st = orig_lstat(path)
                return types.SimpleNamespace(st_mode=st.st_mode, st_file_attributes=0x10)

            def _fake_rmdir(path: str) -> None:
                rmdir_calls.append(path)
                (orig_rmdir if is_real_windows else orig_unlink)(path)

            with patch(
                "install.release_copy.platform.system", return_value="Windows"
            ), patch("install.release_copy.os.lstat", side_effect=_fake_lstat), patch(
                "install.release_copy.os.rmdir", side_effect=_fake_rmdir
            ), patch(
                "install.release_copy.os.unlink",
                side_effect=AssertionError("expected os.rmdir for Windows dir symlink"),
            ):
                safe_unlink(str(live_link))
                safe_unlink(str(broken_link))

            self.assertEqual(rmdir_calls, [str(live_link), str(broken_link)])
            self.assertFalse(live_link.is_symlink())
            self.assertFalse(broken_link.is_symlink())
            self.assertTrue((target_dir / "python.exe").is_file())

            locked_link = root / "locked_runtime"
            stale_old = Path(str(locked_link) + ".old")
            os.symlink(target_dir, locked_link, target_is_directory=True)
            os.symlink(root / "missing_old", stale_old, target_is_directory=True)
            old_rmdir_calls: list[str] = []

            def _locked_rmdir(path: str) -> None:
                if path == str(stale_old):
                    old_rmdir_calls.append(path)
                    (orig_rmdir if is_real_windows else orig_unlink)(path)
                    return
                raise PermissionError("locked")

            with patch(
                "install.release_copy.platform.system", return_value="Windows"
            ), patch("install.release_copy.os.lstat", side_effect=_fake_lstat), patch(
                "install.release_copy.os.rmdir", side_effect=_locked_rmdir
            ), patch(
                "install.release_copy.os.unlink",
                side_effect=AssertionError("expected os.rmdir for Windows .old dir symlink"),
            ):
                safe_unlink(str(locked_link))

            self.assertEqual(old_rmdir_calls, [str(stale_old)])
            self.assertFalse(locked_link.is_symlink())
            self.assertTrue(stale_old.is_symlink())

    def test_safe_unlink_uses_unlink_for_windows_file_symlink_to_dir(self):
        """Verifies safe_unlink uses os.unlink when Windows reparse point lacks dir bit."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            target_dir = root / "target_dir"
            file_link = root / "file_link_to_dir"
            os.symlink(target_dir, file_link, target_is_directory=False)
            target_dir.mkdir()
            orig_lstat = os.lstat
            orig_unlink = os.unlink
            unlink_calls: list[str] = []

            def _file_reparse_lstat(path: str):
                st = orig_lstat(path)
                return types.SimpleNamespace(st_mode=st.st_mode, st_file_attributes=0x400)

            def _track_unlink(path: str) -> None:
                unlink_calls.append(path)
                orig_unlink(path)

            with patch(
                "install.release_copy.platform.system", return_value="Windows"
            ), patch("install.release_copy.os.lstat", side_effect=_file_reparse_lstat), patch(
                "install.release_copy.os.unlink", side_effect=_track_unlink
            ), patch(
                "install.release_copy.os.rmdir",
                side_effect=AssertionError("expected os.unlink for Windows file symlink"),
            ):
                safe_unlink(str(file_link))
            self.assertEqual(unlink_calls, [str(file_link)])
            self.assertFalse(file_link.is_symlink())
            self.assertTrue(target_dir.is_dir())

    def test_stage_launcher_runfiles_skips_overlay_through_unremoved_symlink(self):
        """Verifies Windows runtime staging never overlay-copies through a surviving symlink."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            target_dir = root / "bazel_py"
            target_dir.mkdir()
            built_bin = root / "emu-dev-cli"
            rf_py = root / "emu-dev-cli.runfiles" / "rules_python" / "py"
            rf_py.mkdir(parents=True)
            (rf_py / "python.exe").write_text("py", encoding="utf-8")
            (rf_py / "python3.dll").write_text("dll", encoding="utf-8")
            release_lib = root / "release_lib"
            release_lib.mkdir()
            stale_runtime = release_lib / "python_runtime"
            os.symlink(target_dir, stale_runtime, target_is_directory=True)
            with patch("install.release_copy.safe_unlink"), patch(
                "install.release_copy.os.symlink", side_effect=FileExistsError("exists")
            ):
                stage_launcher_runfiles(str(built_bin), str(release_lib))
            self.assertTrue(stale_runtime.is_symlink())
            self.assertFalse((target_dir / "python.exe").exists())
            self.assertFalse((target_dir / "python3.dll").exists())

    def test_release_src_asset_extensions_bundle_core_web_json_and_js(self):
        """Verifies copy_src_to_release_lib bundles `.json` and `.js` core/web assets."""
        for ext in (".py", ".html", ".md", ".css", ".js", ".json"):
            self.assertIn(ext, RELEASE_SRC_ASSET_EXTENSIONS)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            fake_src = root / "src"
            web_dir = fake_src / "core" / "web"
            web_dir.mkdir(parents=True)
            (web_dir / "whatwg_sandbox_spec.json").write_text(
                '{"version": 1, "note": "测试_🚀_é"}\n', encoding="utf-8"
            )
            (web_dir / "preview_sandbox_client.js").write_text(
                "window.aemuPreview = {};\n", encoding="utf-8"
            )
            (web_dir / "ignore.bin").write_bytes(b"\x00\x01")
            ui_dir = fake_src / "ui" / "gerrit"
            ui_dir.mkdir(parents=True)
            (ui_dir / "tsconfig.json").write_text("{}\n", encoding="utf-8")
            (ui_dir / "tsconfig.test.json").write_text("{}\n", encoding="utf-8")
            release_lib = root / "release_lib"
            copy_src_to_release_lib(str(fake_src), str(release_lib))
            self.assertTrue(
                (release_lib / "core" / "web" / "whatwg_sandbox_spec.json").is_file()
            )
            self.assertIn(
                "测试_🚀_é",
                (release_lib / "core" / "web" / "whatwg_sandbox_spec.json").read_text(
                    encoding="utf-8"
                ),
            )
            self.assertTrue(
                (release_lib / "core" / "web" / "preview_sandbox_client.js").is_file()
            )
            self.assertFalse((release_lib / "core" / "web" / "ignore.bin").exists())
            self.assertFalse(
                (release_lib / "ui" / "gerrit" / "tsconfig.json").exists()
            )
            self.assertFalse(
                (release_lib / "ui" / "gerrit" / "tsconfig.test.json").exists()
            )

    def test_install_launcher_with_sudo_prepends_mkdir_p(self):
        """Verifies install_launcher_with_sudo creates dest dir via `mkdir -p`."""
        from install.installer import install_launcher_with_sudo
        from install.user_home_fs import PosixDirFdUserFs, TargetUserIdentity

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            home = root / "home"
            home.mkdir()
            src_root = root / "repo"
            (src_root / "src").mkdir(parents=True)
            (src_root / "src" / "dummy.py").write_text("X = 1\n",
                                                       encoding="utf-8")
            built_bin = root / "built_bin"
            built_bin.write_bytes(b"#!/bin/sh\n")
            dest_path = root / "sys" / "bin" / "emu-dev-cli"

            ident = TargetUserIdentity(os.geteuid(), os.getegid(), "tester",
                                       home, False, "linux")
            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)

            with patch("install.installer.platform.system",
                       return_value="Linux"), patch(
                           "install.installer.subprocess.run",
                           return_value=MagicMock(returncode=0),
                       ) as mock_run:
                ok = install_launcher_with_sudo(
                    str(built_bin),
                    str(dest_path),
                    source_dir=str(src_root),
                    target_identity=ident,
                    user_fs=ufs,
                )
            self.assertTrue(ok)
            cmd = mock_run.call_args.args[0]
            self.assertEqual(cmd[:3], ["sudo", "sh", "-c"])
            self.assertIn(f"mkdir -p {str(dest_path.parent)}", cmd[3])
            self.assertIn("ln -sfn ", cmd[3])

    def test_restart_running_harness_sidecars_skips_foreign_uid(self):
        """Verifies sidecar restart does NOT SIGTERM processes owned by another UID."""
        from install.installer import restart_running_harness_sidecars
        from install.user_home_fs import TargetUserIdentity

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            sidecar_dir.mkdir(parents=True)
            fake_proc = root / "proc"
            (fake_proc / "12345").mkdir(parents=True)
            os.symlink(sidecar_dir, fake_proc / "12345" / "cwd")

            foreign_ident = TargetUserIdentity(
                uid=os.geteuid() + 999,
                gid=os.getegid(),
                username="other",
                home_dir=root,
                is_sudo_escalated=False,
                platform_name="linux",
            )
            with patch("install.installer.os.kill") as mock_kill:
                restarted = restart_running_harness_sidecars(
                    plugin_dir,
                    proc_root=fake_proc,
                    target_identity=foreign_ident,
                )
            self.assertEqual(restarted, [])
            mock_kill.assert_not_called()

    def test_respawn_sidecar_forwards_dropped_subprocess_kwargs(self):
        """Verifies sidecar respawn applies dropped-privilege kwargs under sudo."""
        if not can_create_symlinks():
            self.skipTest("Symlink creation requires elevated privileges on this host")
        from install.installer import restart_running_harness_sidecars
        from install.user_home_fs import TargetUserIdentity

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            sidecar_dir.mkdir(parents=True)
            proc_root = root / "proc"
            pdir = proc_root / "999999"
            pdir.mkdir(parents=True)
            os.symlink(sidecar_dir, pdir / "cwd")
            (pdir / "cmdline").write_bytes(b"python3\x00server.py\x00")
            (pdir / "environ").write_bytes(b"PATH=/usr/bin\x00SUDO_UID=1001\x00")
            sudo_ident = TargetUserIdentity(
                uid=1001,
                gid=200,
                username="alice",
                home_dir=root / "alice",
                is_sudo_escalated=True,
                platform_name="linux",
            )

            def _fake_kill(pid, sig):
                if sig == 0:
                    raise ProcessLookupError(pid)

            with patch(
                    "install.installer.proc_pid_matches_uid",
                    return_value=True,
            ), patch(
                    "install.installer.os.kill",
                    side_effect=_fake_kill,
            ), patch("install.installer.subprocess.Popen") as mock_popen, patch(
                    "install.user_home_identity._default_getgrouplist",
                    return_value=[200],
            ):
                restarted = restart_running_harness_sidecars(
                    plugin_dir,
                    proc_root=proc_root,
                    sleep_fn=lambda _: None,
                    target_identity=sudo_ident,
                )
            self.assertEqual(restarted, [999999])
            mock_popen.assert_called_once()
            pkw = mock_popen.call_args.kwargs
            self.assertEqual(pkw["user"], 1001)
            self.assertEqual(pkw["group"], 200)
            self.assertEqual(pkw["extra_groups"], [200])
            self.assertNotIn("SUDO_UID", pkw["env"])
            self.assertEqual(pkw["env"]["HOME"], str(root / "alice"))

    def test_reconcile_agent_assets_and_install_init_check_installed_flag(self):
        """Verifies `run_install_cmd` and `run_init` report errors when plugin install fails."""
        from commands.init_cmd import run_init
        from install.installer import reconcile_agent_assets, run_install_cmd
        from install.user_home_fs import PosixDirFdUserFs, TargetUserIdentity

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            home = root / "home"
            home.mkdir()
            ident = TargetUserIdentity(os.geteuid(), os.getegid(), "t", home,
                                       False, "linux")
            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)

            with patch("install.installer.install_skill",
                       return_value=[str(home / "SKILL.md")]), patch(
                           "install.installer.ensure_codesearch_urls_config"
                       ) as mock_cs, patch(
                           "install.installer.refresh_installed_harness_plugin",
                           return_value={
                               "installed": True,
                               "plugin_dir": str(home / "p")
                           },
                       ):
                rec = reconcile_agent_assets(
                    str(home / ".android" / "bin" / "emu-dev-cli"),
                    refresh_plugin_only=True,
                    target_identity=ident,
                    user_fs=ufs,
                )
            self.assertTrue(rec["plugin_installed"])
            self.assertTrue(rec["codesearch_urls_updated"])
            mock_cs.assert_called_once()

            # run_install_cmd checks `installed` before printing success.
            fake_bin = root / "emu-dev-cli"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            with patch.dict(
                    os.environ,
                {"EMU_DEV_CLI_LAUNCHER_EXE": str(fake_bin)}), patch(
                    "install.installer.resolve_session_user_fs",
                    return_value=(ident, ufs)), patch(
                        "install.installer.install_launcher_wrapper"
                    ) as mock_ilw, patch(
                        "install.installer.get_all_source_directories",
                        return_value=[]), patch(
                            "install.installer.reconcile_agent_assets",
                            return_value={
                                "skill_files": [str(home / "SKILL.md")],
                                "harness_plugin": {
                                    "installed": False,
                                    "error": "boom"
                                },
                                "codesearch_urls_updated": True,
                                "plugin_installed": False,
                            },
                        ):
                res = run_install_cmd(
                    argparse.Namespace(path=str(home / "bin" / "emu-dev-cli"),
                                       json=True))
            self.assertEqual(res.exit_code, 1)
            self.assertIs(mock_ilw.call_args.kwargs["refresh_plugin"], False)

            # run_init fails with exit_code=1 when harness plugin install fails.
            with patch("commands.init_cmd.resolve_target_user_identity",
                       return_value=ident), patch(
                           "commands.init_cmd.create_installer_user_home_fs",
                           return_value=ufs), patch(
                               "commands.init_cmd.load_config",
                               return_value={
                                   "source_directories": [{
                                       "path": str(root)
                                   }]
                               },
                           ), patch(
                               "commands.init_cmd.install_skill",
                               return_value=[str(home / "SKILL.md")],
                           ), patch(
                               "commands.init_cmd.install_harness_plugin",
                               return_value={
                                   "installed": False,
                                   "error": "plugin error"
                               },
                           ):
                init_res = run_init(argparse.Namespace(json=True))
            self.assertEqual(init_res.exit_code, 1)

    def test_bazel_runner_version_writer_and_symlink_config_backup(self):
        """Verifies new `BazelRunner`, `write_installed_version`, and `save_config` contracts."""
        from lib.bazel import BAZEL_RUNNER_SUBPROCESS_KWARGS_API, BazelRunner
        from lib.source_config import SOURCE_CONFIG_USER_HOME_FS_API, save_config
        from lib.version import VERSION_TEXT_WRITER_API_VERSION, write_installed_version

        self.assertGreaterEqual(BAZEL_RUNNER_SUBPROCESS_KWARGS_API, 1)
        self.assertGreaterEqual(SOURCE_CONFIG_USER_HOME_FS_API, 1)
        self.assertGreaterEqual(VERSION_TEXT_WRITER_API_VERSION, 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            runner = BazelRunner(
                source_dir=root,
                bazel_binary="bazel",
                subprocess_kwargs={"env": {
                    "HOME": "/tmp/custom"
                }},
            )
            with patch("lib.bazel.subprocess.run",
                       return_value=MagicMock(returncode=0)) as mrun:
                runner.run("//foo:bar")
            self.assertEqual(mrun.call_args.kwargs["env"],
                             {"HOME": "/tmp/custom"})

            written: list[tuple[Path, str]] = []
            write_installed_version(
                str(root / "rel"),
                source_dir=str(root),
                text_writer=lambda p, t: written.append((Path(p), t)),
            )
            self.assertEqual(len(written), 1)
            self.assertEqual(written[0][0].name, "version.json")

            # save_config skips creating a backup when existing path is a symlink.
            home = root / "home"
            android = home / ".android"
            android.mkdir(parents=True)
            real_cfg = root / "external.json"
            real_cfg.write_text('{"old": true}\n', encoding="utf-8")
            cfg_link = android / "emu-dev-cli.json"
            os.symlink(real_cfg, cfg_link)
            saved_calls: list[tuple[Path, str]] = []
            save_config(
                {"source_directories": {}},
                home_dir=home,
                text_writer=lambda p, t: saved_calls.append((Path(p), t)),
            )
            self.assertEqual(len(saved_calls), 1)
            self.assertEqual(saved_calls[0][0].name, "emu-dev-cli.json")
            self.assertFalse((android / "emu-dev-cli.json.bak").exists())

    def test_install_py_reports_plugin_refresh_failure_and_malformed_sudo_uid(
            self):
        """Verifies standalone `install.py` checks `refresh_report['installed']`."""
        import importlib.util

        repo_root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "_test_install_entry", str(repo_root / "install.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with patch("install.user_home_identity.os.geteuid",
                   return_value=0), patch.dict(os.environ,
                                               {"SUDO_UID": "not-a-number"},
                                               clear=False):
            rc = mod.run_install(["--install-path", "/tmp/x"])
        self.assertNotEqual(rc, 0)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            built = root / "emu-dev-cli"
            built.write_text("bin", encoding="utf-8")
            with patch.object(
                    mod, "find_bazel_cmd", return_value="bazel"), patch.object(
                        mod.subprocess,
                        "run",
                        return_value=MagicMock(returncode=0)), patch.object(
                            mod.installer,
                            "resolve_built_artifact",
                            return_value=str(built)), patch.object(
                                mod.installer,
                                "install_launcher_wrapper",
                                return_value={
                                    "installed": False,
                                    "error": "manifest bad"
                                },
                            ), patch.object(
                                mod.installer,
                                "cleanup_legacy_workspace_files"), patch.object(
                                    mod.installer,
                                    "print_path_instructions"), patch.object(
                                        mod, "ensure_codesearch_urls_config"):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc_fail = mod.run_install([
                        "--skip-skill", "--install-path",
                        str(root / "out" / "emu-dev-cli")
                    ])
            self.assertEqual(rc_fail, 1)
            self.assertNotIn("Done. emu-dev-cli installed", buf.getvalue())

            # Lazy parser registration succeeds without home validation, and run_install handles lazy EmuCliError.
            from core.errors import EmuCliError
            from install.installer import InstallCommand

            parser = argparse.ArgumentParser()
            with patch(
                    "install.installer.detect_default_install_path",
                    side_effect=AssertionError(
                        "configure_parser must not probe home"),
            ):
                InstallCommand().configure_parser(parser)
            self.assertIsNone(parser.parse_args([]).path)

            err_buf = io.StringIO()
            with patch.object(
                    mod.installer,
                    "detect_default_install_path",
                    side_effect=EmuCliError(
                        "Symlink ~/.android",
                        remediation="Run without sudo",
                        error_code="SYMLINK_TRAVERSAL_REFUSED",
                    ),
            ), contextlib.redirect_stderr(err_buf):
                rc_lazy_err = mod.run_install(["--skip-skill"])
            self.assertNotEqual(rc_lazy_err, 0)
            self.assertIn("SYMLINK_TRAVERSAL_REFUSED", err_buf.getvalue())

    def test_run_init_passes_sudo_home_and_writer_to_setup(self):
        """Verifies `run_init` forwards target `home_dir` and `text_writer` under sudo."""
        from types import SimpleNamespace
        from commands.init_cmd import run_init
        from install.user_home_fs import PosixDirFdUserFs, TargetUserIdentity
        from install.user_home_posix_ops import DefaultPosixDirFdOps

        class _SandboxOps(DefaultPosixDirFdOps):

            def lstat(self, path: str, *, dir_fd: int | None = None):
                st = super().lstat(path, dir_fd=dir_fd)
                if dir_fd is None and st.st_uid == 65534:
                    return SimpleNamespace(
                        st_mode=st.st_mode,
                        st_uid=0,
                        st_gid=0,
                        st_ino=st.st_ino,
                        st_dev=st.st_dev,
                        st_nlink=st.st_nlink,
                    )
                return st

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            alice_home = root / "alice"
            alice_home.mkdir()
            uid = os.geteuid()
            gid = os.getegid()
            sudo_ident = TargetUserIdentity(uid, gid, "alice", alice_home, True,
                                            "linux")
            ufs = PosixDirFdUserFs(
                sudo_ident,
                ops=_SandboxOps(),
                allow_sticky_tmp_parent=True,
            )

            with patch(
                    "commands.init_cmd.resolve_target_user_identity",
                    return_value=sudo_ident,
            ), patch(
                    "commands.init_cmd.create_installer_user_home_fs",
                    return_value=ufs,
            ), patch(
                    "commands.init_cmd.install_skill",
                    return_value=[str(alice_home / "SKILL.md")],
            ) as mock_install_skill, patch(
                    "commands.init_cmd.install_harness_plugin",
                    return_value={"installed": True},
            ) as mock_install_plugin:
                res = run_init(argparse.Namespace(json=True))

            self.assertEqual(res.exit_code, 0)
            expected_cfg = alice_home / ".android" / "emu-dev-cli.json"
            self.assertTrue(expected_cfg.is_file())
            self.assertEqual(res.data["config_file"], str(expected_cfg))
            self.assertEqual(
                mock_install_skill.call_args.kwargs,
                {
                    "target_identity": sudo_ident,
                    "user_fs": ufs
                },
            )
            self.assertIsNotNone(mock_install_plugin.call_args.kwargs["fs"])

    def test_pstack_skills_flag_wired_through_install_init_and_entrypoint(self):
        """Verifies `--pstack-skills` parser, forwarding, and conditional persistence."""
        import importlib.util
        import json
        from commands.init_cmd import InitCommand, run_init
        from install.installer import InstallCommand, run_install_cmd
        from install.pstack_skills_preference import (
            ENV_HARNESS_INSTALL_STATE_FILE,
            canonical_dest_dir_key,
            read_pstack_skills_preference,
        )
        from install.user_home_fs import TargetUserIdentity, create_installer_user_home_fs
        install_py = Path(__file__).resolve().parents[1] / "install.py"
        spec = importlib.util.spec_from_file_location("emu_dev_cli_top_install", install_py)
        top_install = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(top_install)

        for cmd_cls in (InstallCommand, InitCommand):
            parser = argparse.ArgumentParser()
            cmd_cls().configure_parser(parser)
            self.assertIsNone(parser.parse_args([]).pstack_skills)
            for mode in ("auto", "bundle", "omit"):
                self.assertEqual(
                    parser.parse_args([f"--pstack-skills={mode}"]).pstack_skills, mode
                )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            home = root / "home"
            (home / ".gemini" / "config" / "plugins" / "pstack").mkdir(parents=True)
            plugin_dir = home / ".gemini" / "config" / "plugins" / "aemu-harness"
            state_file = home / ".android" / "emu-dev-cli" / "harness_install_state.json"
            fake_bin = root / "emu-dev-cli"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            ident = TargetUserIdentity(
                os.geteuid(), os.getegid(), "tester", home, False, "linux"
            )
            ufs = create_installer_user_home_fs(ident)

            with patch.dict(os.environ, {
                "EMU_DEV_CLI_LAUNCHER_EXE": str(fake_bin),
                ENV_HARNESS_INSTALL_STATE_FILE: str(state_file),
            }):
                # run_install_cmd persists explicit bundle on installed=True.
                with patch("install.installer.resolve_session_user_fs", return_value=(ident, ufs)), \
                     patch("install.installer.install_launcher_wrapper"), \
                     patch("install.installer.get_all_source_directories", return_value=[]), \
                     patch("install.installer.reconcile_agent_assets", return_value={
                         "skill_files": [str(home / "SKILL.md")],
                         "harness_plugin": {"installed": True, "plugin_dir": str(plugin_dir)},
                         "codesearch_urls_updated": True,
                         "plugin_installed": True,
                     }) as mock_rec:
                    res_ok = run_install_cmd(argparse.Namespace(
                        path=str(home / "bin" / "emu-dev-cli"),
                        pstack_skills="bundle", json=True,
                    ))
                self.assertEqual(res_ok.exit_code, 0)
                self.assertEqual(mock_rec.call_args.kwargs["pstack_skills"], "bundle")
                self.assertEqual(
                    read_pstack_skills_preference(plugin_dir, home_dir=home).mode, "bundle"
                )

                # run_install_cmd does not overwrite when installed=False.
                with patch("install.installer.resolve_session_user_fs", return_value=(ident, ufs)), \
                     patch("install.installer.install_launcher_wrapper"), \
                     patch("install.installer.get_all_source_directories", return_value=[]), \
                     patch("install.installer.reconcile_agent_assets", return_value={
                         "skill_files": [str(home / "SKILL.md")],
                         "harness_plugin": {"installed": False, "error": "boom"},
                         "codesearch_urls_updated": True,
                         "plugin_installed": False,
                     }):
                    res_fail = run_install_cmd(argparse.Namespace(
                        path=str(home / "bin" / "emu-dev-cli"),
                        pstack_skills="omit", json=True,
                    ))
                self.assertEqual(res_fail.exit_code, 1)
                self.assertEqual(
                    read_pstack_skills_preference(plugin_dir, home_dir=home).mode, "bundle"
                )

                # run_init forwards pstack_skills and persists on success.
                with patch("commands.init_cmd.resolve_target_user_identity", return_value=ident), \
                     patch("commands.init_cmd.create_installer_user_home_fs", return_value=ufs), \
                     patch("commands.init_cmd.load_config", return_value={"source_directories": [{"path": str(root)}]}), \
                     patch("commands.init_cmd.install_skill", return_value=[str(home / "SKILL.md")]), \
                     patch("commands.init_cmd.install_harness_plugin", return_value={
                         "installed": True, "plugin_dir": str(plugin_dir)
                     }) as mock_init_plugin:
                    init_ok = run_init(argparse.Namespace(pstack_skills="auto", json=True))
                self.assertEqual(init_ok.exit_code, 0)
                self.assertEqual(mock_init_plugin.call_args.kwargs["pstack_skills"], "auto")
                self.assertEqual(
                    read_pstack_skills_preference(plugin_dir, home_dir=home).mode, "auto"
                )

                # install.py entrypoint forwards --pstack-skills=bundle and persists on success.
                with patch.object(top_install, "resolve_target_user_identity", return_value=ident), \
                     patch.object(top_install, "create_installer_user_home_fs", return_value=ufs), \
                     patch.object(top_install, "find_bazel_cmd", return_value="bazel"), \
                     patch.object(top_install, "ensure_codesearch_urls_config"), \
                     patch("subprocess.run", return_value=MagicMock(returncode=0)), \
                     patch.object(top_install.installer, "resolve_built_artifact", return_value=str(fake_bin)), \
                     patch.object(top_install.installer, "install_launcher_wrapper", return_value={
                         "installed": True, "plugin_dir": str(plugin_dir)
                     }) as mock_wrap, \
                     patch.object(top_install.installer, "install_skill", return_value=[]), \
                     patch.object(top_install.installer, "cleanup_legacy_workspace_files"), \
                     patch.object(top_install.installer, "print_path_instructions"):
                    rc = top_install.run_install([
                        "--install-path", str(home / "bin" / "emu-dev-cli"),
                        "--pstack-skills=bundle", "--yes",
                    ])
                self.assertEqual(rc, 0)
                self.assertEqual(mock_wrap.call_args.kwargs["pstack_skills"], "bundle")
                stored = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(
                    stored["destinations"][canonical_dest_dir_key(plugin_dir)], "bundle"
                )
    def test_release_copy_symlink_chain_symlinked_release_lib_and_rmtree_callbacks(self):
        """Verifies symlink-chain safety, symlinked release_lib guard, and rmtree recovery."""
        from install import release_copy as rc

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            rc._force_remove_readonly(
                os.rmdir,
                str(root / "already_gone"),
                (FileNotFoundError, FileNotFoundError("gone"), None),
            )
            dt_dir = root / "dt_unknown_dir"
            dt_dir.mkdir()
            (dt_dir / "nested.txt").write_text("x", encoding="utf-8")
            rc._force_remove_readonly(
                os.unlink,
                str(dt_dir),
                (IsADirectoryError, IsADirectoryError("is dir"), None),
            )
            self.assertFalse(dt_dir.exists())

            if not can_create_symlinks():
                return

            target_file = root / "real_target.txt"
            target_file.write_text("keep_me", encoding="utf-8")
            dst_link = root / "mid_link"
            src_link = root / "src_link"
            os.symlink(target_file, dst_link)
            os.symlink(dst_link, src_link)
            self.assertTrue(rc.is_same_file_target(str(src_link), str(dst_link)))
            rc.safe_copy2(str(src_link), str(dst_link))
            self.assertTrue(dst_link.is_symlink())
            self.assertEqual(src_link.read_text(encoding="utf-8"), "keep_me")

            repo_root = root / "repo"
            src_dir = repo_root / "src"
            src_dir.mkdir(parents=True)
            (src_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")
            (repo_root / "workflows").mkdir()
            (repo_root / "workflows" / "wf.yaml").write_text("name: wf\n", encoding="utf-8")
            lib_link = root / "release_lib_link"
            os.symlink(src_dir, lib_link, target_is_directory=True)
            copy_src_to_release_lib(str(src_dir), str(lib_link))
            self.assertFalse((src_dir / "workflows").exists())
            from install.user_home_fs import (
                PosixDirFdUserFs,
                TargetUserIdentity,
                WindowsStandardUserFs,
            )
            if hasattr(os, "geteuid") and sys.platform != "win32":
                ident = TargetUserIdentity(
                    os.geteuid(), os.getegid(), "tester", root, False, "linux"
                )
                ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)
            else:
                ident = TargetUserIdentity(0, 0, "tester", root, False, "win32")
                ufs = WindowsStandardUserFs(ident)
            copy_src_to_release_lib(str(src_dir), str(lib_link), user_fs=ufs)
            self.assertTrue((src_dir / "mod.py").is_file())
            self.assertFalse((src_dir / "workflows").exists())

            win_target = root / "win_dir_target"
            win_target.mkdir()
            win_dir_link = root / "win_dir_link"
            os.symlink(win_target, win_dir_link, target_is_directory=True)
            orig_lstat = os.lstat
            orig_rmdir = os.rmdir
            orig_unlink = os.unlink
            is_real_windows = platform.system().lower() == "windows"
            rmdir_seen: list[str] = []

            def _win_lstat(p: str):
                st = orig_lstat(p)
                return types.SimpleNamespace(st_mode=st.st_mode, st_file_attributes=0x10)

            def _win_rmdir(p: str) -> None:
                rmdir_seen.append(p)
                (orig_rmdir if is_real_windows else orig_unlink)(p)

            with patch("install.release_copy.platform.system", return_value="Windows"), patch(
                "install.release_copy.os.lstat", side_effect=_win_lstat
            ), patch("install.release_copy.os.rmdir", side_effect=_win_rmdir):
                rc._force_remove_readonly(
                    os.unlink,
                    str(win_dir_link),
                    (PermissionError, PermissionError("WinError 5"), None),
                )
            self.assertEqual(rmdir_seen, [str(win_dir_link)])
            self.assertFalse(win_dir_link.is_symlink())

            # 5. symlink_already_targets tolerates symlink loops (RuntimeError on Python <= 3.12).
            from install.staging_flow import symlink_already_targets

            loop_a = root / "loop_a"
            loop_b = root / "loop_b"
            os.symlink(loop_b, loop_a)
            os.symlink(loop_a, loop_b)
            self.assertFalse(symlink_already_targets(str(loop_a), str(target_file)))

    def test_copy_resource_monitor_to_release_lib_from_sibling_source(self):
        """Verifies bundling copies emulator_resource_monitor.py from sibling tools/ tree."""
        self.assertEqual(MONITOR_SCRIPT_NAME, rm.MONITOR_SCRIPT_NAME)
        self.assertEqual(BUNDLED_MONITOR_REL_PATH, rm.BUNDLED_MONITOR_REL_PATH)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            fake_src = root / "tools" / "emu-dev-cli" / "src"
            fake_src.mkdir(parents=True)
            sibling_script = (
                root / "tools" / "android_emulator_resource_monitor" / "python" / MONITOR_SCRIPT_NAME
            )
            sibling_script.parent.mkdir(parents=True)
            sibling_script.write_text("# monitor 测试_🚀_é\n", encoding="utf-8")

            release_lib = root / "release_lib"
            copied = copy_resource_monitor_to_release_lib(str(fake_src), str(release_lib))
            expected = release_lib.joinpath(*BUNDLED_MONITOR_REL_PATH)
            self.assertEqual(copied, str(expected))
            self.assertTrue(expected.is_file())
            self.assertIn("测试_🚀_é", expected.read_text(encoding="utf-8"))

    def test_copy_resource_monitor_to_release_lib_from_runfiles_fallback(self):
        """Verifies bundling falls back to Bazel runfiles when no sibling source exists."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            fake_src = root / "standalone" / "src"
            fake_src.mkdir(parents=True)
            rf_dir = root / "emu-dev-cli.runfiles"
            rf_script = (
                rf_dir
                / "aemu"
                / "tools"
                / "android_emulator_resource_monitor"
                / "python"
                / MONITOR_SCRIPT_NAME
            )
            rf_script.parent.mkdir(parents=True)
            rf_script.write_text("# from runfiles\n", encoding="utf-8")

            release_lib = root / "release_lib"
            copied = copy_resource_monitor_to_release_lib(
                str(fake_src), str(release_lib), runfiles_dirs=[str(rf_dir)]
            )
            expected = release_lib.joinpath(*BUNDLED_MONITOR_REL_PATH)
            self.assertEqual(copied, str(expected))
            self.assertEqual(expected.read_text(encoding="utf-8"), "# from runfiles\n")

    def test_install_launcher_wrapper_bundles_resource_monitor(self):
        """Verifies install_launcher_wrapper invokes resource monitor bundling."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            fake_src = root / "tools" / "emu-dev-cli" / "src"
            fake_src.mkdir(parents=True)
            (fake_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
            sibling_script = (
                root / "tools" / "android_emulator_resource_monitor" / "python" / MONITOR_SCRIPT_NAME
            )
            sibling_script.parent.mkdir(parents=True)
            sibling_script.write_text("# bundled via install\n", encoding="utf-8")

            fake_built_bin = root / "built_emu_dev_cli"
            fake_built_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            if platform.system().lower() != "windows":
                fake_built_bin.chmod(0o755)
            fake_release_dir = root / "release"
            dest_launcher = root / "bin" / "emu-dev-cli"

            with patch(
                "install.installer.get_release_package_directory",
                return_value=str(fake_release_dir),
            ), patch(
                "install.installer.resolve_built_artifact",
                return_value=None,
            ):
                install_launcher_wrapper(
                    str(fake_built_bin),
                    str(dest_launcher),
                    source_dir=str(fake_src),
                )

            bundled = fake_release_dir / "lib" / "tools" / MONITOR_SCRIPT_NAME
            self.assertTrue(bundled.is_file())
            self.assertEqual(bundled.read_text(encoding="utf-8"), "# bundled via install\n")

    def test_built_runfiles_candidates_posix_windows_and_generic(self):
        """Verifies runfiles candidate ordering for POSIX, Windows .exe, and other binaries."""
        self.assertEqual(
            built_runfiles_candidates("/opt/bin/emu-dev-cli"),
            [
                "/opt/bin/emu-dev-cli.runfiles",
                "/opt/bin/emu-dev-cli-backend.runfiles",
            ],
        )
        self.assertEqual(
            built_runfiles_candidates("C:/tools/emu-dev-cli.exe"),
            [
                "C:/tools/emu-dev-cli.exe.runfiles",
                "C:/tools/emu-dev-cli.runfiles",
                "C:/tools/emu-dev-cli-backend.exe.runfiles",
                "C:/tools/emu-dev-cli-backend.runfiles",
            ],
        )
        self.assertEqual(
            built_runfiles_candidates("/tmp/custom-launcher"),
            ["/tmp/custom-launcher.runfiles"],
        )

    def test_install_launcher_wrapper_routes_resource_monitor_through_user_fs(self):
        """Verifies resource monitor bundling uses mkdir_fn/copy_fn via user_fs."""
        from install.user_home_fs import PosixDirFdUserFs, TargetUserIdentity

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            home = root / "home"
            home.mkdir()
            fake_src = root / "tools" / "emu-dev-cli" / "src"
            fake_src.mkdir(parents=True)
            (fake_src / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
            sibling_script = (
                root
                / "tools"
                / "android_emulator_resource_monitor"
                / "python"
                / MONITOR_SCRIPT_NAME
            )
            sibling_script.parent.mkdir(parents=True)
            sibling_script.write_text("# routed via user_fs\n", encoding="utf-8")

            fake_built_bin = root / "built_emu_dev_cli"
            fake_built_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            if platform.system().lower() != "windows":
                fake_built_bin.chmod(0o755)
            managed_release = home / ".android" / "emu-dev-cli"
            dest_launcher = home / ".android" / "bin" / "emu-dev-cli"

            ident = TargetUserIdentity(
                os.geteuid(), os.getegid(), "tester", home, False, "linux"
            )
            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)

            # Verify direct mkdir_fn/copy_fn delegation on copy_resource_monitor_to_release_lib.
            mkdir_calls: list[str] = []
            copy_calls: list[tuple[str, str]] = []
            direct_lib = root / "direct_lib"
            copy_resource_monitor_to_release_lib(
                str(fake_src),
                str(direct_lib),
                mkdir_fn=lambda path: mkdir_calls.append(path),
                copy_fn=lambda src, dst: copy_calls.append((src, dst)),
            )
            self.assertEqual(mkdir_calls, [str(direct_lib / "tools")])
            self.assertEqual(
                copy_calls,
                [(str(sibling_script), str(direct_lib / "tools" / MONITOR_SCRIPT_NAME))],
            )

            # Verify install_launcher_wrapper routes tools/ dir creation through user_fs.mkdir.
            with patch(
                "install.installer.resolve_built_artifact",
                return_value=None,
            ), patch.object(
                ufs, "mkdir", wraps=ufs.mkdir
            ) as spy_mkdir:
                install_launcher_wrapper(
                    str(fake_built_bin),
                    str(dest_launcher),
                    source_dir=str(fake_src),
                    target_identity=ident,
                    user_fs=ufs,
                    refresh_plugin=False,
                )

            bundled = managed_release / "lib" / "tools" / MONITOR_SCRIPT_NAME
            self.assertTrue(bundled.is_file())
            self.assertEqual(
                bundled.read_text(encoding="utf-8"), "# routed via user_fs\n"
            )
            created_dirs = [str(c.args[0]) for c in spy_mkdir.call_args_list]
            self.assertIn(str(managed_release / "lib" / "tools"), created_dirs)


if __name__ == "__main__":
    unittest.main()
