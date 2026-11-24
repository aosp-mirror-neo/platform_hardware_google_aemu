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
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

# Ensure src/ is in sys.path
SRC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"
)

from install.installer import (
    KNOWN_LEGACY_SHA256_HASHES,
    RELEASE_SRC_ASSET_EXTENSIONS,
    cleanup_legacy_workspace_files,
    copy_src_to_release_lib,
    install_launcher_wrapper,
    install_skill,
    resolve_built_artifact,
)
from commands.update_cmd import BAZEL_TARGET, _resolve_installer_hooks, run_update_cmd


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

            # Check that release binary exists
            release_bin_name = "emu-dev-cli.exe" if platform.system().lower() == "windows" else "emu-dev-cli"
            installed_release_bin = fake_release_dir / release_bin_name
            self.assertTrue(installed_release_bin.exists())

            # Check that python files were copied to lib/
            installed_main = fake_release_dir / "lib" / "__main__.py"
            self.assertTrue(installed_main.exists())

            # Verify that HTML templates (e.g. templates/gerrit_ui_polygerrit.html) are also copied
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

            # Check that launcher wrapper destination exists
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

            # Should complete with successful exit code 0
            with patch(
                "commands.update_cmd.get_release_package_directory",
                return_value=str(tmp_path / "release"),
            ):
                res = run_update_cmd(args)
            self.assertEqual(res.exit_code, 0)

            # Verify Bazel build was executed
            mock_subproc.assert_called_once()
            call_cmd = mock_subproc.call_args[0][0]
            self.assertEqual(call_cmd[0], "bazel")
            self.assertEqual(call_cmd[1], "build")
            self.assertIn(BAZEL_TARGET, call_cmd)

            # Verify resolve and install were invoked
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

            # Create a template file in hardware/google/aemu/agents/AGENTS.md
            template_agents_dir = root / "hardware" / "google" / "aemu" / "agents"
            template_agents_dir.mkdir(parents=True, exist_ok=True)
            legacy_agents_content = "# Legacy AEMU Agentic Workflow\n"
            (template_agents_dir / "AGENTS.md").write_text(
                legacy_agents_content, encoding="utf-8"
            )

            # Create matching root AGENTS.md
            root_agents_md = root / "AGENTS.md"
            root_agents_md.write_text(legacy_agents_content, encoding="utf-8")

            # Create a legacy .gemini/agents/evolver.md matching a known template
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

            # Create a user-customized file in .gemini/agents/my_custom_agent.md
            custom_agent = gemini_dir / "agents" / "my_custom_agent.md"
            custom_agent.write_text("# User Custom Agent - DO NOT DELETE\n", encoding="utf-8")

            res = cleanup_legacy_workspace_files(root)

            # Matching legacy files should be removed
            self.assertFalse(root_agents_md.exists())
            self.assertFalse(matching_evolver.exists())
            self.assertIn("AGENTS.md", res["removed_files"])
            self.assertIn(".gemini/agents/evolver.md", res["removed_files"])

            # Custom file must be preserved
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

    def test_restart_running_harness_sidecars_and_refresh_plugin(self):
        """Verifies sidecar restart detection via procfs and plugin refresh."""
        import signal
        from install.installer import (
            refresh_installed_harness_plugin,
            restart_running_harness_sidecars,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            plugin_dir = root / "plugins" / "aemu-harness"
            gerrit_sidecar_dir = plugin_dir / "sidecars" / "aemu_gerrit_ui"
            gerrit_sidecar_dir.mkdir(parents=True)
            (gerrit_sidecar_dir / "server.py").write_text("# old __EMU_DEV_CLI_SRC_DIR__\n")

            fake_proc = root / "proc"
            (fake_proc / "424242").mkdir(parents=True)
            os.symlink(gerrit_sidecar_dir, fake_proc / "424242" / "cwd")
            (fake_proc / "999999").mkdir(parents=True)
            os.symlink(root, fake_proc / "999999" / "cwd")

            with patch("install.installer.os.kill") as mock_kill:
                restarted = restart_running_harness_sidecars(plugin_dir, proc_root=fake_proc)
                self.assertEqual(restarted, [424242])
                mock_kill.assert_called_once_with(424242, signal.SIGTERM)

            with patch("install.installer.restart_running_harness_sidecars", return_value=[424242]):
                report = refresh_installed_harness_plugin(
                    str(root / "bin" / "emu-dev-cli"),
                    release_dir=str(root / "release"),
                    target_plugin_dir=plugin_dir,
                )
            self.assertTrue(report["installed"])
            self.assertEqual(report["restarted_sidecar_pids"], [424242])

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


if __name__ == "__main__":
    unittest.main()
