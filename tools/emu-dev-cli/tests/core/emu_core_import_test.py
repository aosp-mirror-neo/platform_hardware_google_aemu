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
"""Hermetic subprocess isolation test verifying `:emu_core` importability."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import clients
import core

_FORBIDDEN_PACKAGES: tuple[str, ...] = (
    "lib",
    "commands",
    "workflows",
    "yaml",
    "protos",
    "src",
)

_MIN_EMU_CORE_MODULES: int = 15

_PROBE_SCRIPT: str = """
import importlib
import json
import pkgutil
import sys

staged_root = sys.argv[1]
forbidden = sys.argv[2:]
# Exclude site/dist packages and repo roots; keep only stdlib + staged_root.
filtered = [
    p for p in sys.path
    if p and "site-packages" not in p and "dist-packages" not in p
]
sys.path[:] = [staged_root, *filtered]

imported = []
for root_name in ("core", "clients"):
    pkg = importlib.import_module(root_name)
    imported.append(root_name)
    for info in pkgutil.walk_packages(pkg.__path__, prefix=f"{root_name}."):
        importlib.import_module(info.name)
        imported.append(info.name)

blocked = {}
for name in forbidden:
    try:
        importlib.import_module(name)
        blocked[name] = "UNEXPECTED_IMPORT"
    except ModuleNotFoundError:
        blocked[name] = "ModuleNotFoundError"

print(json.dumps({"imported": sorted(imported), "blocked": blocked}))
"""


def _resolve_package_dir(pkg_module: object) -> Path:
    pkg_file = getattr(pkg_module, "__file__", None)
    if not pkg_file:
        raise AssertionError(f"Package {pkg_module!r} has no __file__")
    # Preserve Bazel runfiles tree without dereferencing symlinks to workspace.
    return Path(pkg_file).absolute().parent


def _copy_py_package(src_dir: Path, dst_dir: Path) -> None:
    """Copies pure-Python package files without cache or test artifacts."""
    shutil.copytree(
        src_dir,
        dst_dir,
        ignore=shutil.ignore_patterns(
            "__pycache__",
            "*.pyc",
            "*.pyo",
            "*_test.py",
            "test_*.py",
        ),
    )


def _sanitized_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in (
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "TMPDIR",
            "HOME",
            "USERPROFILE",
    ):
        if key in os.environ:
            env[key] = os.environ[key]
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class EmuCoreImportTest(unittest.TestCase):
    """Validates `:emu_core` imports inside an isolated `-I -S` VM."""

    def test_emu_core_packages_import_cleanly_in_isolated_subprocess(
        self,) -> None:
        core_dir = _resolve_package_dir(core)
        clients_dir = _resolve_package_dir(clients)
        self.assertTrue(core_dir.is_dir(), f"Missing core package: {core_dir}")
        self.assertTrue(clients_dir.is_dir(),
                        f"Missing clients package: {clients_dir}")

        with tempfile.TemporaryDirectory(prefix="emu_core_stage_") as tmp:
            stage = Path(tmp) / "测试_🚀_é"
            stage.mkdir()
            _copy_py_package(core_dir, stage / "core")
            _copy_py_package(clients_dir, stage / "clients")
            cmd = [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-X",
                "utf8",
                "-c",
                _PROBE_SCRIPT,
                str(stage),
                *_FORBIDDEN_PACKAGES,
            ]
            proc = subprocess.run(
                cmd,
                cwd=tmp,
                env=_sanitized_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Isolated import probe failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            payload = json.loads(proc.stdout)

        imported = payload["imported"]
        self.assertGreaterEqual(
            len(imported),
            _MIN_EMU_CORE_MODULES,
            f"Expected >= {_MIN_EMU_CORE_MODULES} core/clients modules, "
            f"got {len(imported)}: {imported}",
        )
        self.assertIn("core.architecture_policies", imported)
        self.assertIn("core.architecture_ast", imported)
        self.assertIn("core.architecture_eval", imported)
        self.assertIn("core.architecture_types", imported)
        self.assertIn("core.architecture_validators", imported)
        self.assertIn("clients.oauth", imported)

        blocked = payload["blocked"]
        for pkg_name in _FORBIDDEN_PACKAGES:
            self.assertEqual(
                blocked.get(pkg_name),
                "ModuleNotFoundError",
                f"Package {pkg_name!r} leaked into isolated :emu_core stage",
            )


if __name__ == "__main__":
    unittest.main()
