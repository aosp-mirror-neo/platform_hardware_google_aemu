#!/usr/bin/env python3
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

"""Helper script to detect repository environment using ~/.android/emu-dev-cli.json.

Resolves repository roots, target git paths, and build commands for:
- emu-main-dev: CMake incremental build in external/qemu
- emu-main-next: Bazel build in goldfish emulator workspace

Also supports `--target test-target-file` to validate and atomically seed the
single-line test command file `{cache-dir}/test_target_{state_id}.txt` when an
optional `--test-cmd` is supplied (stdlib-only for direct CLI execution).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import logging
import os
from pathlib import Path
import re
import sys
from typing import Dict, Optional

try:
    from workflows.test_driven_bug_fixer.target_utils import (
        MAX_TEST_TARGET_BYTES,
        atomic_write_utf8,
        check_target_regular_or_absent,
        is_placeholder,
        validate_test_command,
    )
except ImportError:
    from target_utils import (  # type: ignore[import-not-found,no-redef]
        MAX_TEST_TARGET_BYTES,
        atomic_write_utf8,
        check_target_regular_or_absent,
        is_placeholder,
        validate_test_command,
    )

_STATE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")


def get_config_file_path() -> str:
    """Resolves the config file path dynamically (respects EMU_DEV_CLI_CONFIG_PATH)."""
    return os.environ.get(
        "EMU_DEV_CLI_CONFIG_PATH",
        os.path.expanduser("~/.android/emu-dev-cli.json"),
    )


def load_config() -> Dict[str, Dict[str, str]]:
    """Loads the emu-dev-cli configuration file."""
    cfg_path = get_config_file_path()
    if not os.path.exists(cfg_path):
        return {"source_directories": {}}
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception as exc:
        logging.getLogger(__name__).debug("Ignored error in load_config: %s", exc)
    return {"source_directories": {}}


def _is_subpath_or_equal(path: Path, base_path: Path) -> bool:
    try:
        path.resolve().relative_to(base_path.resolve())
        return True
    except ValueError:
        return False


def detect_environment(start_path: Path, branch_hint: Optional[str] = None) -> Dict[str, str]:
    """Detects repository environment using emu-dev-cli.json source_directories,

    with fallback to codebase marker inspection.
    """
    curr = start_path.resolve()
    config = load_config()
    source_dirs = config.get("source_directories", {})

    # 1. Check if branch_hint is specified
    if branch_hint and branch_hint in source_dirs and source_dirs[branch_hint]:
        b_root = Path(source_dirs[branch_hint]).resolve()
        if branch_hint == "emu-main-dev":
            return {
                "env-type": "emu-main-dev",
                "repo-root": str(b_root),
                "repo-dir": str(b_root / "external" / "qemu"),
                "compile-cmd": "cd external/qemu && python3 android/build/python/cmake.py --task Compile",
            }
        elif branch_hint == "emu-main-next":
            return {
                "env-type": "emu-main-next",
                "repo-root": str(b_root),
                "repo-dir": str(b_root),
                "compile-cmd": "bazel build @goldfish//emulator/launcher:launch_emulator",
            }

    # 2. Check if current working path is inside any registered source directory in emu-dev-cli.json
    dev_dir = source_dirs.get("emu-main-dev")
    if dev_dir and _is_subpath_or_equal(curr, Path(dev_dir)):
        b_root = Path(dev_dir).resolve()
        return {
            "env-type": "emu-main-dev",
            "repo-root": str(b_root),
            "repo-dir": str(b_root / "external" / "qemu"),
            "compile-cmd": "cd external/qemu && python3 android/build/python/cmake.py --task Compile",
        }

    next_dir = source_dirs.get("emu-main-next")
    if next_dir and _is_subpath_or_equal(curr, Path(next_dir)):
        b_root = Path(next_dir).resolve()
        return {
            "env-type": "emu-main-next",
            "repo-root": str(b_root),
            "repo-dir": str(b_root),
            "compile-cmd": "bazel build @goldfish//emulator/launcher:launch_emulator",
        }

    # 3. Fallback to filesystem marker inspection (for test environments or unregistered repos)
    candidates = [curr] + list(curr.parents)
    for p in candidates:
        # emu-main-dev root check: external/qemu/android/build/python/cmake.py
        if (p / "external" / "qemu" / "android" / "build" / "python" / "cmake.py").is_file():
            return {
                "env-type": "emu-main-dev",
                "repo-root": str(p),
                "repo-dir": str(p / "external" / "qemu"),
                "compile-cmd": "cd external/qemu && python3 android/build/python/cmake.py --task Compile",
            }

        # Subdirectory inside external/qemu
        if (p / "android" / "build" / "python" / "cmake.py").is_file() and p.name == "qemu":
            repo_root = p.parent.parent if p.parent.name == "external" else p
            return {
                "env-type": "emu-main-dev",
                "repo-root": str(repo_root),
                "repo-dir": str(p),
                "compile-cmd": "cd external/qemu && python3 android/build/python/cmake.py --task Compile",
            }

        # emu-main-next check: MODULE.bazel or WORKSPACE with goldfish
        if (p / "MODULE.bazel").is_file() or (p / "WORKSPACE").is_file():
            if (p / "hardware" / "generic" / "goldfish").is_dir() or (p / "hardware" / "google" / "aemu").is_dir():
                return {
                    "env-type": "emu-main-next",
                    "repo-root": str(p),
                    "repo-dir": str(p),
                    "compile-cmd": "bazel build @goldfish//emulator/launcher:launch_emulator",
                }

    # 4. Generic git checkout (for testing/mocking)
    for p in candidates:
        if (p / ".git").exists():
            return {
                "env-type": "generic",
                "repo-root": str(p),
                "repo-dir": str(p),
                "compile-cmd": "true",
            }

    return {
        "env-type": "unknown",
        "repo-root": str(curr),
        "repo-dir": str(curr),
        "compile-cmd": "true",
    }


def resolve_test_target_path(cache_dir: str | Path, state_id: str) -> Path:
    """Returns validated `{cache_dir}/test_target_{state_id}.txt` path."""
    raw_dir = os.fspath(cache_dir) if cache_dir is not None else ""
    if any(ch in raw_dir for ch in ("\x00", "\n", "\r")):
        raise ValueError(
            "Invalid cache-dir: must not contain NUL or newline characters."
        )
    raw = raw_dir.strip()
    if not raw:
        raise ValueError("Invalid cache-dir: must be non-empty.")
    if is_placeholder(raw):
        raise ValueError(
            f"Refusing unexpanded placeholder in cache-dir: '{raw}'."
        )
    raw_sid = "" if state_id is None else str(state_id)
    if any(ch in raw_sid for ch in ("\x00", "\n", "\r")):
        raise ValueError(
            "Invalid state-id: must not contain NUL or newline characters "
            "(expected [A-Za-z0-9_-]{1,64})."
        )
    sid = raw_sid.strip()
    if not _STATE_ID_RE.match(sid):
        preview = sid if len(sid) <= 64 else f"{sid[:64]}..."
        raise ValueError(
            f"Invalid state-id {preview!r} (expected [A-Za-z0-9_-]{{1,64}})."
        )
    base = Path(raw).resolve()
    target = base / f"test_target_{sid}.txt"
    if target.parent != base:
        raise ValueError(
            f"Resolved test target path '{target}' escapes cache-dir '{base}'."
        )
    return target


def seed_test_target_file(
    cache_dir: str | Path,
    state_id: str,
    test_cmd: str = "",
) -> Path:
    """Seeds `{cache_dir}/test_target_{state_id}.txt` when `test_cmd` is set."""
    target = resolve_test_target_path(cache_dir, state_id)
    if err := check_target_regular_or_absent(target, "test target"):
        raise ValueError(err.removeprefix("Error: "))
    if "\x00" in test_cmd:
        raise ValueError("test-cmd must not contain NUL bytes.")
    if not test_cmd.strip():
        return target
    # Validate the exact LF-terminated payload size before tokenizing so
    # written files always round-trip inside `read_test_target_file`.
    cleaned, _, cmd_err = validate_test_command(
        test_cmd,
        source="test-cmd",
        include_newline_in_limit=True,
    )
    if cmd_err is not None or cleaned is None:
        raise ValueError(
            (cmd_err or "Invalid test-cmd.").removeprefix("Error: ")
        )
    write_err = atomic_write_utf8(
        target,
        cleaned + "\n",
        label="test target",
        temp_fallback="test_target",
        prechecked=True,
    )
    if write_err is not None:
        raise ValueError(write_err.removeprefix("Error: "))
    return target


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Detect repo env metadata.")
    parser.add_argument(
        "--target",
        required=True,
        choices=["repo-root", "compile-cmd", "repo-dir", "env-type", "test-target-file"],
    )
    parser.add_argument("--cwd", default=".", help="Base working directory.")
    parser.add_argument("--branch", default=None, help="Optional branch hint.")
    parser.add_argument("--compile-cmd-override", default="", help="Override compile-cmd.")
    parser.add_argument("--cache-dir", default="", help="Workflow cache dir.")
    parser.add_argument("--state-id", default="", help="Workflow state ID.")
    parser.add_argument("--test-cmd", default="", help="Optional single-line test command.")
    args = parser.parse_args(argv)
    if args.target == "test-target-file":
        try:
            print(seed_test_target_file(args.cache_dir, args.state_id, args.test_cmd))
            return 0
        except (OSError, UnicodeEncodeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    start_path = Path(args.cwd) if args.cwd and args.cwd.strip() else Path.cwd()
    env_info = detect_environment(start_path, branch_hint=args.branch)

    if args.target == "compile-cmd" and args.compile_cmd_override and args.compile_cmd_override.strip():
        print(args.compile_cmd_override.strip())
        return 0

    val = env_info.get(args.target, "")
    print(val)
    return 0


if __name__ == "__main__":
    sys.exit(main())
