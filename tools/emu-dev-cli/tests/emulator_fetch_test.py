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
"""Unit tests for targets.emulator_fetch download, zip, and extraction helpers."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import stat
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from core.process import ProcessResult
from targets import emulator_fetch as ef


class _ScriptedRunner:
    """Minimal ProcessRunner stub for testing CLI download fallback flows."""

    def __init__(self, handler):
        self._handler = handler
        self.calls: list[list[str]] = []

    def run(self, cmd, check=False, **_kwargs):
        del check
        self.calls.append(list(cmd))
        return self._handler(cmd)


class EmulatorFetchTest(unittest.TestCase):
    """Covers CLI/service downloads, zip selection, dir finalization, and extraction."""

    def test_cli_latest_and_build_id_downloads_and_fallbacks(self):
        """Verifies CLI pattern/candidate fallback and failure propagation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "out")
            os.makedirs(dest)

            def _latest_handler(cmd):
                if "[0-9]*" in cmd[-2]:
                    return ProcessResult(args=tuple(cmd), returncode=1, stdout="", stderr="no numeric zip")
                Path(dest, "sdk-repo-linux-emulator-dev.zip").write_bytes(b"zip")
                return ProcessResult(args=tuple(cmd), returncode=0, stdout="", stderr="")

            runner = _ScriptedRunner(_latest_handler)
            req = ef.EmulatorFetchRequest(
                host="linux-x64",
                branch="emu-main-next",
                build_id=None,
                is_latest=True,
                dest_dir=dest,
            )
            res = ef.download_emulator_artifact(
                req, fetch_tool="/usr/bin/fetch_artifact", proc_runner=runner
            )
            self.assertEqual(res.target, "emulator_linux_x64")
            self.assertEqual(res.branch, "emu-main-next")
            self.assertEqual(len(runner.calls), 2)

            bid_dest = os.path.join(tmpdir, "bid")
            os.makedirs(bid_dest)

            def _bid_handler(cmd):
                if "emulator_linux_x64" in cmd:
                    Path(bid_dest, "sdk-repo-linux-emulator-12345.zip").write_bytes(b"zip")
                    return ProcessResult(args=tuple(cmd), returncode=0, stdout="", stderr="")
                return ProcessResult(args=tuple(cmd), returncode=1, stdout="", stderr="404")

            bid_runner = _ScriptedRunner(_bid_handler)
            bid_req = ef.EmulatorFetchRequest(
                host="linux-x64",
                branch="emu-main-next",
                build_id="12345",
                is_latest=False,
                dest_dir=bid_dest,
            )
            bid_res = ef.download_emulator_artifact(
                bid_req, fetch_tool="/usr/bin/fetch_artifact", proc_runner=bid_runner
            )
            self.assertEqual(bid_res.target, "emulator_linux_x64")
            self.assertEqual(bid_res.branch, "emu-main-next")
            self.assertEqual(bid_res.build_id, "12345")

            fail_dest = os.path.join(tmpdir, "fail")
            os.makedirs(fail_dest)
            fail_runner = _ScriptedRunner(
                lambda cmd: ProcessResult(args=tuple(cmd), returncode=1, stdout="", stderr="denied")
            )
            fail_res = ef.download_emulator_artifact(
                ef.EmulatorFetchRequest("linux-x64", "emu-main-next", "999", False, fail_dest),
                fetch_tool="/usr/bin/fetch_artifact",
                proc_runner=fail_runner,
            )
            self.assertIsNone(fail_res.target)
            self.assertEqual(fail_res.error, "denied")

    def test_service_downloads_candidate_fallback_and_warning_context(self):
        """Verifies service list_artifacts fallback, build_id candidate fallback, and warnings."""
        with tempfile.TemporaryDirectory() as tmpdir:
            service = MagicMock()
            service.resolve_build_id.return_value = "17000000"
            service.find_matching_artifact.return_value = None
            service.list_artifacts.return_value = [
                types.SimpleNamespace(name="emulator-symbols-17000000.zip"),
                types.SimpleNamespace(name="sdk-repo-linux-emulator-custom.zip"),
            ]
            req = ef.EmulatorFetchRequest(
                host="linux-x64",
                branch="emu-main-next",
                build_id=None,
                is_latest=True,
                dest_dir=tmpdir,
            )
            res = ef.download_emulator_artifact(
                req, fetch_tool=None, proc_runner=MagicMock(), artifact_service=service
            )
            self.assertEqual(res.target, "emulator_linux_x64")
            self.assertEqual(res.build_id, "17000000")
            service.download_artifact.assert_called_once_with(
                "17000000", "emulator_linux_x64", "sdk-repo-linux-emulator-custom.zip", tmpdir
            )

            bid_service = MagicMock()
            bid_service.find_matching_artifact.side_effect = [
                RuntimeError("first target missing"),
                "sdk-repo-darwin_aarch64-emulator-55555.zip",
            ]
            bid_req = ef.EmulatorFetchRequest(
                host="mac-arm64",
                branch="emu-main-next",
                build_id="55555",
                is_latest=False,
                dest_dir=tmpdir,
            )
            bid_res = ef.download_emulator_artifact(
                bid_req, fetch_tool=None, proc_runner=MagicMock(), artifact_service=bid_service
            )
            self.assertEqual(bid_res.target, "emulator_mac_aarch64")
            self.assertEqual(bid_res.branch, "emu-main-next")

            broken_service = MagicMock()
            broken_service.resolve_build_id.side_effect = RuntimeError("quota exceeded")
            with self.assertLogs("targets.emulator_fetch", level="WARNING") as logs:
                err_res = ef.download_emulator_artifact(
                    req, fetch_tool=None, proc_runner=MagicMock(), artifact_service=broken_service
                )
            self.assertIsNone(err_res.target)
            self.assertIn("quota exceeded", err_res.error)
            joined = "\n".join(logs.output)
            self.assertIn("host=linux-x64", joined)
            self.assertIn("branch=emu-main-next", joined)
            self.assertIn(tmpdir, joined)

    def test_select_main_zips_and_finalize_output_dir(self):
        """Verifies zip filtering and output directory move/overwrite behavior."""
        with tempfile.TemporaryDirectory() as tmpdir:
            sym_zip = os.path.join(tmpdir, "emulator-symbols-1.zip")
            bp_zip = os.path.join(tmpdir, "emulator-breakpad-1.zip")
            main_zip = os.path.join(tmpdir, "sdk-repo-linux-emulator-1.zip")
            for p in (sym_zip, bp_zip):
                Path(p).write_bytes(b"s")
            self.assertEqual(sorted(ef.select_main_zips(tmpdir)), sorted([sym_zip, bp_zip]))
            Path(main_zip).write_bytes(b"m")
            self.assertEqual(ef.select_main_zips(tmpdir), [main_zip])

            kept_dir, kept_zips = ef.finalize_output_dir(
                tmpdir, tmpdir, "linux-x64", "1", [main_zip]
            )
            self.assertEqual(kept_dir, tmpdir)
            self.assertEqual(kept_zips, [main_zip])

            out_root = os.path.join(tmpdir, "default_out")
            final_dir = os.path.join(out_root, "emulator-linux-x64-ut_1")
            src_dir = os.path.join(tmpdir, "staging")
            os.makedirs(src_dir)
            Path(src_dir, "sdk-repo-linux-emulator-ut.zip").write_bytes(b"new")
            os.makedirs(final_dir, exist_ok=True)
            Path(final_dir, "stale.txt").write_text("old", encoding="utf-8")
            with patch.object(ef, "_DEFAULT_OUTPUT_ROOT", out_root):
                moved_dir, moved_zips = ef.finalize_output_dir(
                    src_dir, None, "linux-x64", "ut_1", []
                )
            self.assertEqual(moved_dir, final_dir)
            self.assertFalse(os.path.exists(os.path.join(final_dir, "stale.txt")))
            self.assertEqual(
                moved_zips,
                [os.path.join(final_dir, "sdk-repo-linux-emulator-ut.zip")],
            )

            same_zip = os.path.join(final_dir, "sdk-repo-linux-emulator-ut.zip")
            aliased_dest = final_dir + os.sep
            with patch.object(ef, "_DEFAULT_OUTPUT_ROOT", out_root):
                same_dir, same_zips = ef.finalize_output_dir(
                    aliased_dest, None, "linux-x64", "ut_1", [same_zip]
                )
            self.assertEqual(same_dir, aliased_dest)
            self.assertEqual(same_zips, [same_zip])
            self.assertTrue(os.path.isfile(same_zip))

    def test_extract_emulator_archive_chmod_windows_skip_corrupt_and_unicode_path(self):
        """Verifies archive extraction, POSIX chmod, Windows skip, corrupt warning, and UTF-8 paths."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest_dir = os.path.join(tmpdir, "emu_测试_🚀")
            os.makedirs(dest_dir)
            zip_path = os.path.join(dest_dir, "emulator.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("emulator/emulator", "#!/bin/sh\n")
                zf.writestr("emulator/qemu-system-x86_64", "bin")
                zf.writestr("emulator/bin/helper", "bin")
                zf.writestr("emulator/run.sh", "#!/bin/sh\n")
                zf.writestr("emulator/README.txt", "notes")

            extracted_dir, binary_path = ef.extract_emulator_archive(zip_path, dest_dir)
            self.assertEqual(binary_path, os.path.join(extracted_dir, "emulator", "emulator"))
            if platform.system().lower() != "windows":
                for rel in (
                    "emulator/emulator",
                    "emulator/qemu-system-x86_64",
                    "emulator/bin/helper",
                    "emulator/run.sh",
                ):
                    mode = stat.S_IMODE(os.stat(os.path.join(extracted_dir, rel)).st_mode)
                    self.assertTrue(mode & stat.S_IXUSR, f"expected +x on {rel}")

            win_dest = os.path.join(tmpdir, "win_dest")
            with patch("targets.emulator_fetch.platform.system", return_value="Windows"), patch(
                "targets.emulator_fetch.os.chmod"
            ) as mock_chmod:
                win_ext, win_bin = ef.extract_emulator_archive(zip_path, win_dest)
            mock_chmod.assert_not_called()
            self.assertEqual(win_bin, os.path.join(win_ext, "emulator", "emulator"))

            bad_zip = os.path.join(dest_dir, "corrupt.zip")
            Path(bad_zip).write_bytes(b"not a zip")
            bad_dest = os.path.join(tmpdir, "bad_out")
            with self.assertLogs("targets.emulator_fetch", level="WARNING") as logs:
                bad_ext, bad_bin = ef.extract_emulator_archive(bad_zip, bad_dest)
            self.assertIsNone(bad_bin)
            self.assertIn(bad_ext, "\n".join(logs.output))
            self.assertIn("emulator_binary", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
