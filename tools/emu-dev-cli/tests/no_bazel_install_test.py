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

"""Hermetic and integration tests for `install.py --no-bazel`."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from core.errors import SubprocessError, UsageError
from core.process import FakeProcessCall, FakeProcessRunner, ProcessResult
from install import no_bazel
from install.user_home_fs import TargetUserIdentity, create_installer_user_home_fs
from lib.version import UNKNOWN_COMMIT, read_installed_version
from testlib.git_repo import TempGitRepo

_REPO_CLI_ROOT = Path(__file__).resolve().parents[1]


def _load_top_install_module():
    spec = importlib.util.spec_from_file_location(
        "_test_no_bazel_install_entry", str(_REPO_CLI_ROOT / "install.py")
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_executable(path: Path, content: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if platform.system().lower() != "windows":
        path.chmod(0o755)
    return path


def _build_synthetic_aemu_tree(root: Path, *, with_git: bool = False) -> Path:
    """Creates a minimal synthetic `aemu` tree matching sparse-checkout layout."""
    cli_dir = root / "tools" / "emu-dev-cli"
    src_dir = cli_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "__main__.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({\n"
        "    'argv': sys.argv[1:],\n"
        "    'pycache': os.environ.get('PYTHONPYCACHEPREFIX', ''),\n"
        "    'launcher': os.environ.get('EMU_DEV_CLI_LAUNCHER_EXE', ''),\n"
        "    'pythonpath': os.environ.get('PYTHONPATH', ''),\n"
        "}))\n",
        encoding="utf-8",
    )
    (cli_dir / "skills").mkdir(parents=True, exist_ok=True)
    (cli_dir / "skills" / "SKILL.md").write_text(
        "# synthetic emu-dev-cli skill fixture\n", encoding="utf-8"
    )
    (cli_dir / "docs").mkdir(parents=True, exist_ok=True)
    (cli_dir / "docs" / "README.md").write_text("# docs\n", encoding="utf-8")
    (cli_dir / "workflows").mkdir(parents=True, exist_ok=True)
    (cli_dir / "workflows" / "sample.yaml").write_text("name: sample\n", encoding="utf-8")

    grpc_pkg = root / "protos" / "aemu-grpc" / "src" / "aemu"
    (grpc_pkg / "proto").mkdir(parents=True, exist_ok=True)
    (grpc_pkg / "__init__.py").write_text("", encoding="utf-8")
    (grpc_pkg / "proto" / "__init__.py").write_text("", encoding="utf-8")

    for svc in no_bazel.PROTO_SERVICE_DIRS:
        svc_dir = root / "protos" / "services" / svc
        svc_dir.mkdir(parents=True, exist_ok=True)
        proto_name = svc.replace("/", "_").replace("-", "_")
        (svc_dir / f"{proto_name}.proto").write_text(
            f'syntax = "proto3";\npackage test.{proto_name};\n',
            encoding="utf-8",
        )
    if with_git:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.test"], cwd=root, check=True
        )
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "feat(test): Seed synthetic aemu"],
            cwd=root,
            check=True,
        )
    return root


def _make_fake_protoc_handler(call: FakeProcessCall) -> ProcessResult:
    """Simulates `protoc` generating `*_pb2.py` and `*_pb2_grpc.py` into `--python_out`."""
    out_dir: Path | None = None
    proto_args: list[Path] = []
    for arg in call.args[1:]:
        if arg.startswith("--python_out="):
            out_dir = Path(arg.split("=", 1)[1])
        elif arg.endswith(".proto"):
            proto_args.append(Path(arg))
    assert out_dir is not None
    for proto in proto_args:
        stem = proto.stem
        (out_dir / f"{stem}_pb2.py").write_text(
            f"PROTO_NAME = {stem!r}\n", encoding="utf-8"
        )
        (out_dir / f"{stem}_pb2_grpc.py").write_text(
            f"GRPC_NAME = {stem!r}\n", encoding="utf-8"
        )
    # Non-proto stray file should not be copied into release lib.
    (out_dir / "ignored_notes.txt").write_text("skip\n", encoding="utf-8")
    return ProcessResult(args=call.args, returncode=0)


def _make_real_smoke_handler(call: FakeProcessCall) -> ProcessResult:
    """Executes the staged bash launcher during hermetic tests."""
    proc = subprocess.run(
        list(call.args),
        env=dict(call.env) if call.env is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return ProcessResult(
        args=call.args,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


class NoBazelHelpersTest(unittest.TestCase):
    """Tests pure helpers and validation guards in `install.no_bazel`."""

    def test_resolve_aemu_root_handles_standalone_and_repo_layouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            standalone = _build_synthetic_aemu_tree(root / "sparse_aemu")
            self.assertEqual(
                no_bazel.resolve_aemu_root(standalone / "tools" / "emu-dev-cli"),
                standalone,
            )
            self.assertEqual(no_bazel.resolve_aemu_root(standalone), standalone)

            repo = root / "workspace"
            nested_aemu = _build_synthetic_aemu_tree(
                repo / "hardware" / "google" / "aemu"
            )
            self.assertEqual(no_bazel.resolve_aemu_root(repo), nested_aemu)
            self.assertEqual(
                no_bazel.resolve_aemu_root(nested_aemu / "tools" / "emu-dev-cli" / "src"),
                nested_aemu,
            )

            empty = root / "empty"
            empty.mkdir()
            with self.assertRaises(UsageError):
                no_bazel.resolve_aemu_root(empty)

    def test_validate_commit_sha(self) -> None:
        self.assertIsNone(no_bazel.validate_commit_sha(None))
        self.assertEqual(
            no_bazel.validate_commit_sha("  ABCDEF1234567890  "),
            "abcdef1234567890",
        )
        self.assertEqual(no_bazel.validate_commit_sha("1234567"), "1234567")
        for bad in ("", "   ", "unknown", "abc123", "zzzzzzz", "deadbeef;rm"):
            with self.assertRaises(UsageError, msg=bad):
                no_bazel.validate_commit_sha(bad)

    def test_resolve_protoc_tools_explicit_which_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            fake_protoc = _make_executable(root / "protoc")
            fake_grpc = _make_executable(root / "grpc_python_plugin")
            non_exec = root / "not_exec"
            non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
            if platform.system().lower() != "windows":
                non_exec.chmod(0o644)

            p, g = no_bazel.resolve_protoc_tools(str(fake_protoc), str(fake_grpc))
            self.assertEqual((p, g), (str(fake_protoc), str(fake_grpc)))

            mapping = {"protoc": str(fake_protoc), "grpc_python_plugin": str(fake_grpc)}
            p2, g2 = no_bazel.resolve_protoc_tools(which_fn=mapping.get)
            self.assertEqual((p2, g2), (str(fake_protoc), str(fake_grpc)))

            if platform.system().lower() != "windows":
                with self.assertRaises(UsageError):
                    no_bazel.resolve_protoc_tools(str(non_exec), str(fake_grpc))

            with patch.object(no_bazel, "_DEFAULT_PROTOC_PATHS", ()), patch.object(
                no_bazel, "_DEFAULT_GRPC_PLUGIN_PATHS", ()
            ):
                with self.assertRaises(UsageError):
                    no_bazel.resolve_protoc_tools(which_fn=lambda _: None)

    def test_proto_service_dirs_match_aemu_proto_build_file(self) -> None:
        aemu_root = _REPO_CLI_ROOT.parents[1]
        build_file = aemu_root / "protos" / "aemu-grpc" / "src" / "aemu" / "proto" / "BUILD.bazel"
        if not build_file.is_file():
            self.skipTest("aemu proto BUILD.bazel not present in test sandbox")
        text = build_file.read_text(encoding="utf-8")
        referenced = sorted(
            set(re.findall(r'"//protos/services/([^":]+):', text))
        )
        self.assertEqual(sorted(no_bazel.PROTO_SERVICE_DIRS), referenced)

    def test_resolve_no_bazel_version_source_git_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            nogit = _build_synthetic_aemu_tree(root / "nogit", with_git=False)
            self.assertEqual(
                no_bazel.resolve_no_bazel_version_source(nogit)["commit"],
                UNKNOWN_COMMIT,
            )
            pinned = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
            rec = no_bazel.resolve_no_bazel_version_source(nogit, commit_override=pinned)
            self.assertEqual(rec["commit"], pinned)
            self.assertEqual(rec["commit_short"], pinned[:8])
            self.assertFalse(rec["dirty"])

        with TempGitRepo() as repo:
            repo.write_file("tools/emu-dev-cli/src/__main__.py", "print('ok')\n")
            repo.git.add(["tools"], cwd=repo.path, check=True)
            repo.git.commit("feat(cli): Test commit subject", cwd=repo.path, check=True)
            head_sha = repo.head_sha()

            from_git = no_bazel.resolve_no_bazel_version_source(repo.path)
            self.assertEqual(from_git["commit"], head_sha)
            self.assertEqual(from_git["commit_subject"], "feat(cli): Test commit subject")

            matching_prefix = no_bazel.resolve_no_bazel_version_source(
                repo.path, commit_override=head_sha[:10]
            )
            self.assertEqual(matching_prefix["commit"], head_sha)
            self.assertEqual(
                matching_prefix["commit_subject"], "feat(cli): Test commit subject"
            )

            different = "deadbeef1234567890abcdef1234567890abcdef"
            overridden = no_bazel.resolve_no_bazel_version_source(
                repo.path, commit_override=different
            )
            self.assertEqual(overridden["commit"], different)
            self.assertEqual(overridden["commit_subject"], "")

    def test_collect_service_protos_raises_on_missing_subdirectory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            aemu_root = _build_synthetic_aemu_tree(root / "partial_aemu")
            shutil.rmtree(aemu_root / "protos" / "services" / "incubating" / "car")
            with self.assertRaises(UsageError) as ctx:
                no_bazel.collect_service_protos(aemu_root)
            self.assertIn("incubating/car", str(ctx.exception))

    def test_write_posix_launcher_refuses_unremovable_unmanaged_symlink(self) -> None:
        if platform.system().lower() == "windows":
            self.skipTest("--no-bazel is POSIX-only")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            home = root / "home"
            home.mkdir()
            target_file = root / "protected_target"
            target_file.write_text("original\n", encoding="utf-8")
            target_file.chmod(0o600)
            unmanaged_link = root / "outside" / "emu-dev-cli"
            unmanaged_link.parent.mkdir()
            os.symlink(target_file, unmanaged_link)
            ident = TargetUserIdentity(
                os.geteuid(), os.getegid(), "tester", home, False, "linux"
            )
            ufs = create_installer_user_home_fs(ident)
            with patch.object(no_bazel._release_copy, "safe_unlink", return_value=None):
                with self.assertRaises(PermissionError):
                    no_bazel.write_posix_launcher(unmanaged_link, user_fs=ufs)
            self.assertEqual(target_file.read_text(encoding="utf-8"), "original\n")
            self.assertEqual(stat.S_IMODE(target_file.stat().st_mode), 0o600)


class NoBazelInstallFlowTest(unittest.TestCase):
    """Tests `install_without_bazel`, generated launcher, and `install.py` CLI."""

    def _make_home_identity(self, home: Path):
        ident = TargetUserIdentity(
            os.geteuid(), os.getegid(), "tester", home, False, "linux"
        )
        return ident, create_installer_user_home_fs(ident)

    def test_install_without_bazel_stages_protos_launcher_version_and_extra_bins(
        self,
    ) -> None:
        if platform.system().lower() == "windows":
            self.skipTest("--no-bazel is POSIX-only")

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            aemu_root = _build_synthetic_aemu_tree(root / "aemu_src", with_git=False)
            home = root / "home with space"
            home.mkdir()
            # Simulate an external symlinked `~/.gemini/config` directory.
            external_config = root / "external_config_target"
            external_config.mkdir()
            (home / ".gemini").mkdir()
            os.symlink(external_config, home / ".gemini" / "config")

            fake_protoc = _make_executable(root / "tools" / "protoc")
            fake_grpc = _make_executable(root / "tools" / "grpc_python_plugin")
            runner = FakeProcessRunner()
            runner.register_prefix([str(fake_protoc)], _make_fake_protoc_handler)
            runner.register_prefix(["emu-dev-cli", "--version"], _make_real_smoke_handler)

            ident, ufs = self._make_home_identity(home)
            primary = home / ".android" / "bin" / "emu-dev-cli"
            extra_local = home / ".local" / "bin"
            extra_jetski = home / ".gemini" / "jetski" / "bin"
            pinned_sha = "0123456789abcdef0123456789abcdef01234567"

            # None of the bin directories exist before install.
            self.assertFalse(primary.parent.exists())
            self.assertFalse(extra_local.exists())
            self.assertFalse(extra_jetski.exists())

            res = no_bazel.install_without_bazel(
                aemu_root,
                primary,
                extra_bin_dirs=[str(extra_local), "~/.gemini/jetski/bin", str(extra_local)],
                commit=pinned_sha,
                skip_skill=True,
                protoc_path=str(fake_protoc),
                grpc_plugin_path=str(fake_grpc),
                target_identity=ident,
                user_fs=ufs,
                runner=runner,
                platform_name="Linux",
            )

            self.assertEqual(res.proto_count, len(no_bazel.PROTO_SERVICE_DIRS))
            self.assertEqual(res.skill_files, ())
            self.assertEqual(
                res.installed_paths,
                (primary, extra_local / "emu-dev-cli", extra_jetski / "emu-dev-cli"),
            )
            # Protos copied to BOTH lib/aemu/proto and top-level lib/ (ignoring stray txt).
            lib_dir = res.release_dir / "lib"
            for stem in ("adb", "emulator_controller", "incubating_car"):
                for suffix in ("_pb2.py", "_pb2_grpc.py"):
                    fname = f"{stem}{suffix}"
                    self.assertTrue((lib_dir / "aemu" / "proto" / fname).is_file(), fname)
                    self.assertTrue((lib_dir / fname).is_file(), fname)
            self.assertFalse((lib_dir / "ignored_notes.txt").exists())
            self.assertTrue((lib_dir / "aemu" / "__init__.py").is_file())
            self.assertTrue((lib_dir / "docs" / "README.md").is_file())
            self.assertTrue((lib_dir / "workflows" / "sample.yaml").is_file())

            # version.json records pinned commit.
            ver = read_installed_version(res.release_dir)
            assert ver is not None
            self.assertEqual(ver["commit"], pinned_sha)
            self.assertEqual(ver["commit_short"], pinned_sha[:8])

            # --skip-skill did not touch ~/.gemini/config/skills.
            self.assertFalse((external_config / "skills").exists())

            # Launcher is executable and runs via all symlinks with PYTHONPYCACHEPREFIX.
            mode = stat.S_IMODE(os.stat(res.release_bin).st_mode)
            self.assertEqual(mode & 0o111, 0o111)
            for link in res.installed_paths:
                self.assertTrue(link.is_symlink(), link)
                self.assertEqual(link.resolve(), res.release_bin.resolve())

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home),
            }
            proc = subprocess.run(
                [str(extra_jetski / "emu-dev-cli"), "--hello", "world"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["argv"], ["--hello", "world"])
            self.assertEqual(
                payload["pycache"], str(home / ".cache" / "emu-dev-cli" / "pycache")
            )
            self.assertEqual(payload["launcher"], str(res.release_bin))
            self.assertEqual(payload["pythonpath"], str(lib_dir))

            # Launcher honors caller PYTHONPYCACHEPREFIX and tolerates unset HOME.
            custom_cache = str(root / "custom_pycache")
            proc_custom = subprocess.run(
                [str(extra_local / "emu-dev-cli"), "ping"],
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "PYTHONPYCACHEPREFIX": custom_cache,
                },
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertEqual(json.loads(proc_custom.stdout)["pycache"], custom_cache)

            proc_no_home = subprocess.run(
                [str(primary), "ping"],
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertEqual(json.loads(proc_no_home.stdout)["pycache"], "")

            # Codesearch config written without touching ~/.gemini.
            self.assertTrue((home / ".android" / "emu-dev-cli.json").is_file())

    def test_install_without_bazel_installs_skill_when_not_skipped(self) -> None:
        if platform.system().lower() == "windows":
            self.skipTest("--no-bazel is POSIX-only")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            aemu_root = _build_synthetic_aemu_tree(root / "aemu_src", with_git=False)
            home = root / "home"
            home.mkdir()
            fake_protoc = _make_executable(root / "protoc")
            fake_grpc = _make_executable(root / "grpc_python_plugin")
            runner = FakeProcessRunner()
            runner.register_prefix([str(fake_protoc)], _make_fake_protoc_handler)
            runner.register_prefix(["emu-dev-cli", "--version"], _make_real_smoke_handler)
            ident, ufs = self._make_home_identity(home)

            res = no_bazel.install_without_bazel(
                aemu_root,
                home / ".android" / "bin" / "emu-dev-cli",
                skip_skill=False,
                protoc_path=str(fake_protoc),
                grpc_plugin_path=str(fake_grpc),
                target_identity=ident,
                user_fs=ufs,
                runner=runner,
                platform_name="Linux",
            )
            installed_skill = (
                home / ".gemini" / "config" / "skills" / "emu_dev_cli" / "SKILL.md"
            )
            self.assertTrue(res.skill_files)
            self.assertTrue(installed_skill.is_file())
            self.assertEqual(
                installed_skill.read_text(encoding="utf-8"),
                "# synthetic emu-dev-cli skill fixture\n",
            )

    def test_install_without_bazel_rejects_windows_and_protoc_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            aemu_root = _build_synthetic_aemu_tree(root / "aemu_src", with_git=False)
            home = root / "home"
            home.mkdir()
            with self.assertRaises(UsageError):
                no_bazel.install_without_bazel(
                    aemu_root,
                    home / "emu-dev-cli.exe",
                    platform_name="Windows",
                )

            if platform.system().lower() == "windows":
                return

            fake_protoc = _make_executable(root / "protoc")
            fake_grpc = _make_executable(root / "grpc_python_plugin")
            ident, ufs = self._make_home_identity(home)

            with self.assertRaises(UsageError):
                no_bazel.install_without_bazel(
                    aemu_root,
                    home / ".android" / "bin" / "emu-dev-cli",
                    extra_bin_dirs=["  "],
                    protoc_path=str(fake_protoc),
                    grpc_plugin_path=str(fake_grpc),
                    target_identity=ident,
                    user_fs=ufs,
                    platform_name="Linux",
                )

            # Pre-populate an existing install; failed protoc must leave lib/, launcher,
            # and version.json completely intact.
            existing_rel = home / ".android" / "emu-dev-cli"
            (existing_rel / "lib").mkdir(parents=True, exist_ok=True)
            (existing_rel / "lib" / "__main__.py").write_text("# prior main\n", encoding="utf-8")
            (existing_rel / "emu-dev-cli").write_text("#!/bin/sh\n# prior bin\n", encoding="utf-8")
            (existing_rel / "version.json").write_text('{"commit": "prior"}\n', encoding="utf-8")

            failing_runner = FakeProcessRunner()
            failing_runner.register_prefix(
                [str(fake_protoc)],
                ProcessResult(args=(str(fake_protoc),), returncode=1, stderr="protoc syntax error"),
            )
            with self.assertRaises(SubprocessError):
                no_bazel.install_without_bazel(
                    aemu_root,
                    home / ".android" / "bin" / "emu-dev-cli",
                    skip_skill=True,
                    protoc_path=str(fake_protoc),
                    grpc_plugin_path=str(fake_grpc),
                    target_identity=ident,
                    user_fs=ufs,
                    runner=failing_runner,
                    platform_name="Linux",
                )
            self.assertEqual(
                (existing_rel / "lib" / "__main__.py").read_text(encoding="utf-8"),
                "# prior main\n",
            )
            self.assertEqual(
                (existing_rel / "emu-dev-cli").read_text(encoding="utf-8"),
                "#!/bin/sh\n# prior bin\n",
            )
            self.assertEqual(
                (existing_rel / "version.json").read_text(encoding="utf-8"),
                '{"commit": "prior"}\n',
            )

    def test_install_without_bazel_clears_stale_lib_and_preserves_harness_state(
        self,
    ) -> None:
        if platform.system().lower() == "windows":
            self.skipTest("--no-bazel is POSIX-only")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            aemu_root = _build_synthetic_aemu_tree(root / "aemu_src", with_git=False)
            home = root / "home"
            home.mkdir()
            ident, ufs = self._make_home_identity(home)

            # Simulate a prior Bazel install with stale lib/grpc and harness state.
            existing_rel = home / ".android" / "emu-dev-cli"
            (existing_rel / "lib" / "grpc").mkdir(parents=True, exist_ok=True)
            (existing_rel / "lib" / "grpc" / "__init__.py").write_text(
                "raise ImportError('stale bazel grpc')\n", encoding="utf-8"
            )
            (existing_rel / "lib" / "obsolete_mod.py").write_text("# old\n", encoding="utf-8")
            state_payload = '{"version": 1, "destinations": {"/tmp/p": "bundle"}}\n'
            (existing_rel / "harness_install_state.json").write_text(
                state_payload, encoding="utf-8"
            )

            fake_protoc = _make_executable(root / "protoc")
            fake_grpc = _make_executable(root / "grpc_python_plugin")
            runner = FakeProcessRunner()
            runner.register_prefix([str(fake_protoc)], _make_fake_protoc_handler)
            runner.register_prefix(["emu-dev-cli", "--version"], _make_real_smoke_handler)

            res = no_bazel.install_without_bazel(
                aemu_root,
                home / ".android" / "bin" / "emu-dev-cli",
                skip_skill=True,
                protoc_path=str(fake_protoc),
                grpc_plugin_path=str(fake_grpc),
                target_identity=ident,
                user_fs=ufs,
                runner=runner,
                platform_name="Linux",
            )
            self.assertFalse((res.release_dir / "lib" / "grpc").exists())
            self.assertFalse((res.release_dir / "lib" / "obsolete_mod.py").exists())
            self.assertEqual(
                (res.release_dir / "harness_install_state.json").read_text(encoding="utf-8"),
                state_payload,
            )
            leftovers = [
                p.name for p in (home / ".android").iterdir()
                if p.name.startswith(".emu-dev-cli.")
            ]
            self.assertEqual(leftovers, [])

    def test_install_without_bazel_smoke_failure_preserves_prior_install_and_shims(
        self,
    ) -> None:
        if platform.system().lower() == "windows":
            self.skipTest("--no-bazel is POSIX-only")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            aemu_root = _build_synthetic_aemu_tree(root / "aemu_src", with_git=False)
            # Break the candidate CLI so the `--version` smoke check fails.
            (aemu_root / "tools" / "emu-dev-cli" / "src" / "__main__.py").write_text(
                "import sys; sys.stderr.write('broken cli\\n'); sys.exit(2)\n",
                encoding="utf-8",
            )
            home = root / "home"
            home.mkdir()
            ident, ufs = self._make_home_identity(home)

            existing_rel = home / ".android" / "emu-dev-cli"
            (existing_rel / "lib").mkdir(parents=True, exist_ok=True)
            (existing_rel / "lib" / "__main__.py").write_text("# prior ok\n", encoding="utf-8")
            prior_bin = _make_executable(existing_rel / "emu-dev-cli", "#!/bin/sh\necho prior\n")
            (existing_rel / "version.json").write_text('{"commit": "prior"}\n', encoding="utf-8")
            (existing_rel / "harness_install_state.json").write_text('{"version": 1}\n', encoding="utf-8")
            other_bin = _make_executable(root / "prior_custom_bin", "#!/bin/sh\necho custom\n")
            primary_shim = home / ".android" / "bin" / "emu-dev-cli"
            local_shim = home / ".local" / "bin" / "emu-dev-cli"
            primary_shim.parent.mkdir(parents=True, exist_ok=True)
            local_shim.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(other_bin, primary_shim)
            os.symlink(other_bin, local_shim)

            fake_protoc = _make_executable(root / "protoc")
            fake_grpc = _make_executable(root / "grpc_python_plugin")
            runner = FakeProcessRunner()
            runner.register_prefix([str(fake_protoc)], _make_fake_protoc_handler)
            runner.register_prefix(["emu-dev-cli", "--version"], _make_real_smoke_handler)

            with self.assertRaises(SubprocessError) as ctx:
                no_bazel.install_without_bazel(
                    aemu_root,
                    primary_shim,
                    extra_bin_dirs=[str(local_shim.parent)],
                    skip_skill=True,
                    protoc_path=str(fake_protoc),
                    grpc_plugin_path=str(fake_grpc),
                    target_identity=ident,
                    user_fs=ufs,
                    runner=runner,
                    platform_name="Linux",
                )
            self.assertIn("broken cli", str(ctx.exception))
            self.assertEqual(
                (existing_rel / "lib" / "__main__.py").read_text(encoding="utf-8"),
                "# prior ok\n",
            )
            self.assertEqual(prior_bin.read_text(encoding="utf-8"), "#!/bin/sh\necho prior\n")
            self.assertEqual(
                (existing_rel / "version.json").read_text(encoding="utf-8"),
                '{"commit": "prior"}\n',
            )
            self.assertEqual(
                (existing_rel / "harness_install_state.json").read_text(encoding="utf-8"),
                '{"version": 1}\n',
            )
            # Shims must not have moved.
            self.assertEqual(primary_shim.resolve(), other_bin.resolve())
            self.assertEqual(local_shim.resolve(), other_bin.resolve())
            leftovers = [
                p.name for p in (home / ".android").iterdir()
                if p.name.startswith(".emu-dev-cli.")
            ]
            self.assertEqual(leftovers, [])

    def test_release_dir_guards_and_swap_rollback(self) -> None:
        if platform.system().lower() == "windows":
            self.skipTest("--no-bazel is POSIX-only")
        from install import no_bazel_stage

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            aemu_root = _build_synthetic_aemu_tree(root / "aemu_src", with_git=False)
            home = root / "home"
            home.mkdir()
            ident, ufs = self._make_home_identity(home)
            cli_src = aemu_root / "tools" / "emu-dev-cli" / "src"

            for bad_rel in (
                home,
                aemu_root,
                aemu_root / "tools" / "emu-dev-cli",
                cli_src / "nested_release",
            ):
                with self.assertRaises(UsageError, msg=bad_rel):
                    no_bazel_stage.validate_release_dir_target(
                        bad_rel, cli_src, home_dir=home, user_fs=ufs
                    )

            # Smoke check disables bytecode writes and uses a 60s timeout.
            smoke_runner = FakeProcessRunner()
            smoke_runner.register_prefix(
                ["emu-dev-cli", "--version"],
                ProcessResult(args=("emu-dev-cli", "--version"), returncode=0),
            )
            no_bazel_stage.smoke_check_staged_launcher(
                root / "emu-dev-cli", root / "smoke_tmp", runner=smoke_runner
            )
            smoke_call = smoke_runner.calls[0]
            assert smoke_call.env is not None
            self.assertEqual(smoke_call.env.get("PYTHONDONTWRITEBYTECODE"), "1")
            self.assertEqual(smoke_call.timeout_sec, 60.0)

            # Cleanup failure in finally must not mask the primary exception.
            with patch.object(
                no_bazel_stage, "safe_rmtree", side_effect=OSError("cleanup denied")
            ):
                with self.assertRaisesRegex(RuntimeError, "primary boom"):
                    no_bazel_stage.stage_smoke_and_swap_release(
                        home / ".android" / "emu-dev-cli-cleanup-test",
                        root / "smoke_tmp",
                        lambda _stage: (_ for _ in ()).throw(RuntimeError("primary boom")),
                        user_fs=ufs,
                        runner=smoke_runner,
                    )

            rel_dir = home / ".android" / "emu-dev-cli"
            stage_rel = home / ".android" / ".emu-dev-cli.stage-test"
            (rel_dir / "lib").mkdir(parents=True)
            (rel_dir / "lib" / "marker.txt").write_text("old\n", encoding="utf-8")
            (stage_rel / "lib").mkdir(parents=True)
            (stage_rel / "lib" / "marker.txt").write_text("new\n", encoding="utf-8")

            real_replace = ufs.ops.replace
            calls = []

            def flaky_replace(src_name, dst_name, src_fd, dst_fd):
                calls.append((src_name, dst_name))
                if len(calls) == 2:
                    raise OSError("simulated rename failure")
                return real_replace(src_name, dst_name, src_fd, dst_fd)

            with patch.object(ufs.ops, "replace", side_effect=flaky_replace):
                with self.assertRaises(OSError):
                    no_bazel_stage.swap_staged_release_dir(stage_rel, rel_dir, user_fs=ufs)
            # Prior release must be restored after rollback.
            self.assertEqual(
                (rel_dir / "lib" / "marker.txt").read_text(encoding="utf-8"),
                "old\n",
            )

    def test_top_level_install_py_dispatches_no_bazel_and_validates_flags(self) -> None:
        mod = _load_top_install_module()

        for bad_argv in (
            ["--commit", "abcdef12"],
            ["--commit", ""],
            ["--protoc", ""],
            ["--grpc-python-plugin", ""],
        ):
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_bad = mod.run_install(bad_argv)
            self.assertNotEqual(rc_bad, 0, bad_argv)
            self.assertIn("--no-bazel", err_buf.getvalue())

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            home = root / "home"
            home.mkdir()
            ident = TargetUserIdentity(
                os.geteuid(), os.getegid(), "tester", home, False, "linux"
            )
            ufs = create_installer_user_home_fs(ident)
            fake_result = no_bazel.NoBazelInstallResult(
                release_dir=home / ".android" / "emu-dev-cli",
                release_bin=home / ".android" / "emu-dev-cli" / "emu-dev-cli",
                installed_paths=(
                    home / ".android" / "bin" / "emu-dev-cli",
                    home / ".local" / "bin" / "emu-dev-cli",
                ),
                proto_count=23,
                version_record={"commit": "abcdef12", "commit_short": "abcdef12"},
                skill_files=(),
            )
            out_buf = io.StringIO()
            with patch.object(mod, "resolve_target_user_identity", return_value=ident), \
                 patch.object(mod, "create_installer_user_home_fs", return_value=ufs), \
                 patch.object(mod.no_bazel, "resolve_aemu_root", return_value=root), \
                 patch.object(mod.no_bazel, "install_without_bazel", return_value=fake_result) as mock_nb, \
                 patch.object(mod.installer, "print_path_instructions"), \
                 patch.object(mod.subprocess, "run", side_effect=AssertionError("Bazel must not run")), \
                 contextlib.redirect_stdout(out_buf):
                rc = mod.run_install([
                    "--no-bazel",
                    "--skip-skill",
                    "--install-path", "~/.android/bin/emu-dev-cli",
                    "--commit", "abcdef12",
                    "--extra-bin-dir", str(home / ".local" / "bin"),
                    "--extra-bin-dir", str(home / ".gemini" / "jetski" / "bin"),
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(
                mock_nb.call_args.args[1], home / ".android" / "bin" / "emu-dev-cli"
            )
            self.assertEqual(mock_nb.call_args.kwargs["commit"], "abcdef12")
            self.assertTrue(mock_nb.call_args.kwargs["skip_skill"])
            self.assertEqual(
                mock_nb.call_args.kwargs["extra_bin_dirs"],
                [str(home / ".local" / "bin"), str(home / ".gemini" / "jetski" / "bin")],
            )
            self.assertIn("Compiled 23 service proto(s)", out_buf.getvalue())

            # Bazel mode also honors --extra-bin-dir without skipping normal install.
            built_bin = root / "built" / "emu-dev-cli"
            _make_executable(built_bin)
            rel_bin = home / ".android" / "emu-dev-cli" / "emu-dev-cli"
            _make_executable(rel_bin)
            extra_bazel_dir = home / ".extra" / "bin"
            with patch.object(mod, "resolve_target_user_identity", return_value=ident), \
                 patch.object(mod, "create_installer_user_home_fs", return_value=ufs), \
                 patch.object(mod, "find_bazel_cmd", return_value="bazel"), \
                 patch.object(mod, "ensure_codesearch_urls_config"), \
                 patch.object(mod.subprocess, "run", return_value=MagicMock(returncode=0)), \
                 patch.object(mod.installer, "resolve_built_artifact", return_value=str(built_bin)), \
                 patch.object(mod.installer, "install_launcher_wrapper", return_value=None), \
                 patch.object(mod.installer, "cleanup_legacy_workspace_files"), \
                 patch.object(mod.installer, "print_path_instructions"):
                rc_bazel = mod.run_install([
                    "--skip-skill",
                    "--install-path", str(home / ".android" / "bin" / "emu-dev-cli"),
                    "--extra-bin-dir", str(extra_bazel_dir),
                ])
            self.assertEqual(rc_bazel, 0)
            if platform.system().lower() != "windows":
                self.assertTrue((extra_bazel_dir / "emu-dev-cli").is_symlink())
                self.assertEqual((extra_bazel_dir / "emu-dev-cli").resolve(), rel_bin.resolve())

    def test_live_protoc_no_bazel_install_smoke(self) -> None:
        if platform.system().lower() == "windows":
            self.skipTest("--no-bazel is POSIX-only")
        aemu_root = _REPO_CLI_ROOT.parents[1]
        if not (aemu_root / "protos" / "services").is_dir():
            self.skipTest("aemu protos/services not present in test sandbox")
        protoc = shutil.which("protoc") or ("/usr/bin/protoc" if os.access("/usr/bin/protoc", os.X_OK) else None)
        grpc_plugin = shutil.which("grpc_python_plugin") or (
            "/usr/bin/grpc_python_plugin"
            if os.access("/usr/bin/grpc_python_plugin", os.X_OK)
            else None
        )
        if not protoc or not grpc_plugin:
            self.skipTest("system protoc / grpc_python_plugin unavailable")

        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir).resolve() / "home"
            home.mkdir()
            ident, ufs = self._make_home_identity(home)
            # Pre-seed stale Bazel lib/grpc and harness state to verify clean upgrade.
            prior_rel = home / ".android" / "emu-dev-cli"
            (prior_rel / "lib" / "grpc").mkdir(parents=True)
            (prior_rel / "lib" / "grpc" / "__init__.py").write_text(
                "raise ImportError('stale bazel grpc')\n", encoding="utf-8"
            )
            (prior_rel / "harness_install_state.json").write_text(
                '{"version": 1, "destinations": {}}\n', encoding="utf-8"
            )
            res = no_bazel.install_without_bazel(
                aemu_root,
                home / ".android" / "bin" / "emu-dev-cli",
                extra_bin_dirs=[str(home / ".local" / "bin"), str(home / ".gemini" / "jetski" / "bin")],
                skip_skill=True,
                protoc_path=protoc,
                grpc_plugin_path=grpc_plugin,
                target_identity=ident,
                user_fs=ufs,
            )
            self.assertGreaterEqual(res.proto_count, 20)
            self.assertFalse((res.release_dir / "lib" / "grpc").exists())
            self.assertTrue((res.release_dir / "harness_install_state.json").is_file())
            self.assertTrue(
                (res.release_dir / "lib" / "aemu" / "proto" / "emulator_controller_pb2.py").is_file()
            )
            self.assertTrue(
                (res.release_dir / "lib" / "emulator_controller_pb2.py").is_file()
            )
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home),
            }
            proc = subprocess.run(
                [str(home / ".gemini" / "jetski" / "bin" / "emu-dev-cli"), "--version"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertIn("emu-dev-cli", proc.stdout)
            help_proc = subprocess.run(
                [str(home / ".local" / "bin" / "emu-dev-cli"), "otto", "--help"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertIn("setup", help_proc.stdout)
            import_proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import aemu.proto.emulator_controller_pb2, emulator_controller_pb2; print('ok')",
                ],
                env={**env, "PYTHONPATH": str(res.release_dir / "lib")},
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertEqual(import_proc.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
