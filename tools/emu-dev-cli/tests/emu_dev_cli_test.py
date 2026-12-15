import unittest
import os
import sys

SRC_DIR = os.path.abspath(
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"
    )
)
if sys.path and sys.path[0] != SRC_DIR:
    sys.path.insert(0, SRC_DIR)
if "install" in sys.modules and not hasattr(sys.modules["install"], "__path__"):
    del sys.modules["install"]

from commands.launch import resolve_emulator_executable, prepare_environment
from install.installer import detect_default_install_path, copy_src_to_release_lib


class EmuDevCliTest(unittest.TestCase):

    def test_detect_default_install_path(self):
        install_path = detect_default_install_path()
        self.assertTrue(
            install_path.endswith("emu-dev-cli")
            or install_path.endswith("emu-dev-cli.exe")
        )

    def test_copy_src_to_release_lib(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            copy_src_to_release_lib(SRC_DIR, tmp_dir)
            self.assertTrue(os.path.exists(os.path.join(tmp_dir, "__main__.py")))
            self.assertTrue(
                os.path.exists(os.path.join(tmp_dir, "commands", "launch.py"))
            )
            self.assertTrue(
                os.path.exists(
                    os.path.join(tmp_dir, "workflows", "hello_world_example", "workflow.yaml")
                )
            )
            copy_src_to_release_lib(tmp_dir, tmp_dir)

    def test_prepare_environment(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            lib64_dir = os.path.join(tmp_dir, "lib64")
            os.makedirs(lib64_dir, exist_ok=True)
            env = prepare_environment(tmp_dir)
            if sys.platform.startswith("linux"):
                self.assertIn("LD_LIBRARY_PATH", env)
                self.assertIn(lib64_dir, env["LD_LIBRARY_PATH"])

    def test_find_bazel_cmd(self):
        from commands.update_cmd import find_bazel_cmd
        import tempfile
        import platform
        system = platform.system().lower()
        machine = platform.machine().lower()
        p_dir = "linux-x86_64"
        if system == "darwin":
            p_dir = (
                "darwin-arm64" if machine in ("arm64", "aarch64") else "darwin-x86_64"
            )
        elif system == "windows":
            p_dir = "windows-x86_64"

        with tempfile.TemporaryDirectory() as tmp_dir:
            bazel_dir = os.path.join(tmp_dir, "prebuilts", "bazel", p_dir)
            os.makedirs(bazel_dir, exist_ok=True)
            bazel_name = "bazel.exe" if system == "windows" else "bazel"
            mock_bazel = os.path.join(bazel_dir, bazel_name)
            with open(mock_bazel, "w") as f:
                f.write("#!/bin/sh\necho 1\n")
            os.chmod(mock_bazel, 0o755)
            resolved = find_bazel_cmd(tmp_dir)
            self.assertEqual(os.path.abspath(resolved), os.path.abspath(mock_bazel))

    def test_parse_crash_id(self):
        from commands.crash import parse_crash_id

        self.assertEqual(parse_crash_id("05d8356e2f800000"), "05d8356e2f800000")
        self.assertEqual(
            parse_crash_id("https://crash.corp.google.com/05d8356e2f800000"),
            "05d8356e2f800000",
        )
        self.assertEqual(
            parse_crash_id("go/crash/05d8356e2f800000"), "05d8356e2f800000"
        )

    def test_extract_top_fault_frame(self):
        from commands.crash import extract_top_fault_frame

        sample_dump = """
Crashing Thread:
#0 0x00007f123456 in abort () from /lib64/libc.so.6
#1 0x00007f123457 in android::FrameBuffer::post() at FrameBuffer.cpp:142
#2 0x00007f123458 in RenderThread::main() at RenderThread.cpp:88
"""
        func, file_info = extract_top_fault_frame(sample_dump)
        self.assertEqual(func, "android::FrameBuffer::post")
        self.assertEqual(file_info, "FrameBuffer.cpp:142")

    def test_resolve_crashadvisor_path(self):
        from lib.workspace import WorkspacePathResolver

        advisor_path = WorkspacePathResolver("emu-main-next").find_directory(
            "hardware/generic/goldfish/emulator/crashreport/tool/advisor"
        )
        self.assertIsNotNone(advisor_path)
        self.assertTrue(os.path.exists(advisor_path))
        self.assertTrue(os.path.exists(os.path.join(advisor_path, "advisor.py")))

    def test_crash_parser_registration(self):
        import argparse
        from commands import crash

        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="subcommand")
        crash.register_parser(subparsers)

        args = parser.parse_args(["crash", "find-bug", "123456"])
        self.assertEqual(args.subcommand, "crash")
        self.assertEqual(args.crash_cmd, "find-bug")
        self.assertEqual(args.crash_id, "123456")

        args = parser.parse_args(["crash", "autofix", "654321", "--dry-run"])
        self.assertEqual(args.crash_cmd, "autofix")
        self.assertTrue(args.dry_run)

        args = parser.parse_args(["crash", "analyze", "05d8356e2f800000"])
        self.assertEqual(args.subcommand, "crash")
        self.assertEqual(args.crash_cmd, "analyze")
        self.assertEqual(args.crash_id, "05d8356e2f800000")

    def test_get_crashadvisor_sandbox_dir(self):
        from commands.crash import get_crashadvisor_sandbox_dir

        sandbox = get_crashadvisor_sandbox_dir("05d8356e2f800000")
        self.assertIn("crashadvisor_05d8356e2f800000_", sandbox)

    def test_acquire_auth_token(self):
        from commands.crash import acquire_auth_token

        self.assertEqual(acquire_auth_token("Bearer my_test_token\n"), "my_test_token")
        self.assertEqual(acquire_auth_token("my_test_token"), "my_test_token")

    def test_ensure_crashadvisor_imports(self):
        from commands.crash import ensure_crashadvisor_imports

        modules = ensure_crashadvisor_imports()
        self.assertIn("advisor", modules)
        self.assertIn("symbols", modules)
        self.assertIn("buganizer", modules)

    def test_is_path_secure_user_owned(self):
        import tempfile
        from commands.crash import is_path_secure_user_owned

        with tempfile.TemporaryDirectory() as tmp_dir:
            os.chmod(tmp_dir, 0o700)
            self.assertTrue(is_path_secure_user_owned(tmp_dir, is_dir=True))
            self.assertFalse(
                is_path_secure_user_owned(tmp_dir, is_dir=False)
            )

            if os.name != "nt":
                os.chmod(tmp_dir, 0o777)
                self.assertFalse(is_path_secure_user_owned(tmp_dir, is_dir=True))

                os.chmod(tmp_dir, 0o700)

            test_file = os.path.join(tmp_dir, "test.sh")
            with open(test_file, "w") as f:
                f.write("#!/bin/sh\necho test\n")
            os.chmod(test_file, 0o700)
            self.assertTrue(is_path_secure_user_owned(test_file, is_dir=False))
            self.assertFalse(
                is_path_secure_user_owned(test_file, is_dir=True)
            )

            if os.name != "nt":
                os.chmod(test_file, 0o777)
                self.assertFalse(is_path_secure_user_owned(test_file, is_dir=False))

            symlink_path = os.path.join(tmp_dir, "test_symlink.sh")
            os.chmod(test_file, 0o700)
            os.symlink(test_file, symlink_path)
            self.assertFalse(is_path_secure_user_owned(symlink_path, is_dir=False))

            self.assertFalse(
                is_path_secure_user_owned(
                    os.path.join(tmp_dir, "nonexistent.sh"), is_dir=False
                )
            )

    def test_json_mode_stdout_purity_across_subcommands(self):
        import argparse
        from io import StringIO
        import json
        import tempfile
        from unittest.mock import MagicMock, patch

        from commands.update_cmd import run_update_cmd

        with tempfile.TemporaryDirectory() as tmp_dir:
            fake_bin = os.path.join(tmp_dir, "emu-dev-cli")
            with open(fake_bin, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n")
            buf = StringIO()
            with patch(
                "commands.update_cmd.get_source_directory", return_value=tmp_dir
            ), patch(
                "commands.update_cmd.get_release_package_directory",
                return_value=os.path.join(tmp_dir, "release"),
            ), patch(
                "commands.update_cmd.find_bazel_cmd", return_value="bazel"
            ), patch(
                "commands.update_cmd.subprocess.run",
                return_value=MagicMock(returncode=0, stdout="", stderr=""),
            ), patch(
                "commands.update_cmd.resolve_built_artifact", return_value=fake_bin
            ), patch(
                "commands.update_cmd.install_launcher_wrapper"
            ), patch(
                "commands.update_cmd.install_skill", return_value=[]
            ), patch(
                "commands.update_cmd.ensure_codesearch_urls_config"
            ), patch(
                "sys.stdout", buf
            ):
                res = run_update_cmd(argparse.Namespace(json=True, verbose=True, path=fake_bin))
            self.assertEqual(res.exit_code, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["status"], "success")
            self.assertEqual(parsed["action"], "update")

        from commands.docs import run_docs_index

        buf = StringIO()
        with patch("commands.docs.discover_wiki_documents", return_value=[]), patch(
            "sys.stdout", buf
        ):
            res = run_docs_index(argparse.Namespace(json=True, category="all"))
        self.assertEqual(res.exit_code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["status"], "success")
        self.assertEqual(parsed["action"], "docs index")

        from commands.tidy.add_cmd import handle_tidy_add

        with tempfile.TemporaryDirectory() as tmp_dir:
            build_file = os.path.join(tmp_dir, "BUILD.bazel")
            with open(build_file, "w", encoding="utf-8") as f:
                f.write('cc_library(name = "my_lib", srcs = ["a.cc"])\n')
            buf = StringIO()
            with patch(
                "commands.tidy.add_cmd.get_source_directory", return_value=tmp_dir
            ), patch("sys.stdout", buf):
                res = handle_tidy_add(
                    argparse.Namespace(path=build_file, targets=None, json=True)
                )
            self.assertEqual(res.exit_code, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["status"], "success")
            self.assertEqual(parsed["action"], "tidy add")

        from commands.crash.autofix import CrashAutofixCommand
        from core.context import ExecutionContext

        with tempfile.TemporaryDirectory() as tmp_dir:
            rca_path = os.path.join(tmp_dir, "rca_summary.md")
            with open(rca_path, "w", encoding="utf-8") as f:
                f.write(
                    "```yaml\nactionability:\n  fixable: true\n  target_file: a.cc\n  target_function: foo\n```\n"
                )
            ctx = ExecutionContext.for_testing()
            cmd = CrashAutofixCommand()
            args = argparse.Namespace(
                crash_id="05d8356e2f800000",
                token="tok",
                dry_run=True,
                force=False,
                work_dir=tmp_dir,
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok)
            self.assertEqual(res.data["status"], "dry_run")
            self.assertEqual(res.data["action"], "crash autofix")


if __name__ == "__main__":
    unittest.main()

