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
"""Atomic sibling staging, smoke-check, and swap helpers for `--no-bazel`."""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
from pathlib import Path
import secrets
import stat
from typing import Any

from core.errors import EmuCliError, UsageError
from core.process import ProcessRunner
from install import staging_flow as _staging_flow
from install.installer_fs_ops import (
    ensure_managed_dir,
    is_managed_path,
    safe_copy_file,
    safe_rmtree,
    safe_unlink_managed,
)
from install.pstack_skills_preference import HARNESS_INSTALL_STATE_FILENAME
from install.user_home_fs import UserHomeFs

LOGGER = logging.getLogger(__name__)
SMOKE_CHECK_TIMEOUT_SEC: float = 60.0
PRESERVED_RELEASE_STATE_FILES: tuple[str, ...] = (
    HARNESS_INSTALL_STATE_FILENAME,
)


def make_sibling_temp_path(rel_dir: Path, tag: str) -> Path:
    """Returns a unique hidden sibling path beside `rel_dir` on the same FS."""
    token = secrets.token_hex(6)
    return rel_dir.parent / f".{rel_dir.name}.{tag}-{os.getpid()}-{token}"


def validate_release_dir_target(
    rel_dir: Path,
    cli_src_dir: Path,
    *,
    home_dir: Path,
    user_fs: UserHomeFs | None,
) -> None:
    """Rejects unsafe `release_dir` targets (root, home dir, or source tree)."""
    del user_fs
    resolved_rel = rel_dir.resolve()
    resolved_src = cli_src_dir.resolve()
    if rel_dir == rel_dir.parent or resolved_rel == home_dir.resolve():
        raise UsageError(
            f"Refusing --no-bazel install into root or home directory '{rel_dir}'.",
            remediation="Choose a dedicated subdirectory such as ~/.android/emu-dev-cli.",
        )
    if (
        _staging_flow.is_same_dir_target(str(cli_src_dir), str(rel_dir / "lib"))
        or resolved_src == resolved_rel
        or resolved_src.is_relative_to(resolved_rel)
        or resolved_rel.is_relative_to(resolved_src)
    ):
        raise UsageError(
            f"Refusing --no-bazel install because release directory '{rel_dir}' "
            f"overlaps source directory '{cli_src_dir}'.",
            remediation="Choose a release directory outside the aemu source tree.",
        )


def smoke_check_staged_launcher(
    stage_bin: Path,
    smoke_tmp_dir: Path,
    *,
    runner: ProcessRunner,
) -> None:
    """Verifies the staged launcher executes `--version` cleanly before swap."""
    smoke_home = smoke_tmp_dir / "smoke_home"
    smoke_pycache = smoke_tmp_dir / "smoke_pycache"
    smoke_home.mkdir(parents=True, exist_ok=True)
    smoke_pycache.mkdir(parents=True, exist_ok=True)
    smoke_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    smoke_env["HOME"] = str(smoke_home)
    smoke_env["PYTHONPYCACHEPREFIX"] = str(smoke_pycache)
    smoke_env["PYTHONDONTWRITEBYTECODE"] = "1"
    runner.run(
        [str(stage_bin), "--version"],
        env=smoke_env,
        timeout_sec=SMOKE_CHECK_TIMEOUT_SEC,
        check=True,
        remediation=(
            "Verify system python3 and required packages can execute the staged "
            "emu-dev-cli launcher, or retry installation via Bazel."
        ),
    )


def _is_regular_file_nofollow(
    parent_dir: Path, name: str, user_fs: UserHomeFs | None
) -> bool:
    """Returns True when `parent_dir/name` is a regular file (never follows links)."""
    if is_managed_path(parent_dir, user_fs):
        assert user_fs is not None
        parent_st = user_fs.probe_dir_entry_nofollow(parent_dir.parent, parent_dir.name)
        if parent_st is None or stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
            return False
        entry_st = user_fs.probe_dir_entry_nofollow(parent_dir, name)
        return entry_st is not None and stat.S_ISREG(entry_st.st_mode)
    try:
        parent_st = os.lstat(parent_dir)
        if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
            return False
        entry_st = os.lstat(parent_dir / name)
        return stat.S_ISREG(entry_st.st_mode)
    except OSError:
        return False


def preserve_release_state_files(
    rel_dir: Path,
    stage_rel: Path,
    *,
    user_fs: UserHomeFs | None,
) -> None:
    """Copies preserved regular state files from `rel_dir` into `stage_rel`."""
    for filename in PRESERVED_RELEASE_STATE_FILES:
        if _is_regular_file_nofollow(rel_dir, filename, user_fs):
            safe_copy_file(rel_dir / filename, stage_rel / filename, user_fs)


def _swap_managed_dir(
    stage_rel: Path,
    rel_dir: Path,
    backup_rel: Path,
    user_fs: Any,
) -> bool:
    """Atomically swaps `stage_rel` into `rel_dir` via descriptor-anchored rename."""
    pfd, rel_name = user_fs.open_parent_fd(rel_dir, create=True)
    had_existing = False
    try:
        try:
            existing_st = user_fs.ops.lstat(rel_name, dir_fd=pfd)
            if existing_st.st_uid not in (0, user_fs.identity.uid):
                raise EmuCliError(
                    f"Refusing to replace release directory '{rel_dir}' owned by "
                    f"uid={existing_st.st_uid}.",
                    error_code="TARGET_UNTRUSTED_OWNER",
                    remediation=f"Fix ownership of '{rel_dir}' and retry.",
                )
            had_existing = True
        except FileNotFoundError:
            had_existing = False

        if had_existing:
            user_fs.ops.replace(rel_name, backup_rel.name, pfd, pfd)
        try:
            user_fs.ops.replace(stage_rel.name, rel_name, pfd, pfd)
        except BaseException:
            if had_existing:
                try:
                    user_fs.ops.replace(backup_rel.name, rel_name, pfd, pfd)
                except OSError as rollback_exc:
                    LOGGER.warning(
                        "Failed to roll back release directory '%s': %s",
                        rel_dir, rollback_exc,
                    )
            raise
    finally:
        user_fs.ops.close(pfd)
    return had_existing


def swap_staged_release_dir(
    stage_rel: Path,
    rel_dir: Path,
    *,
    user_fs: UserHomeFs | None,
) -> None:
    """Replaces `rel_dir` with `stage_rel`, rolling back if promotion fails."""
    backup_rel = make_sibling_temp_path(rel_dir, "prev")
    managed = (
        is_managed_path(rel_dir, user_fs)
        and is_managed_path(stage_rel, user_fs)
        and hasattr(user_fs, "open_parent_fd")
        and hasattr(user_fs, "ops")
    )
    if managed:
        had_existing = _swap_managed_dir(stage_rel, rel_dir, backup_rel, user_fs)
    else:
        ensure_managed_dir(rel_dir.parent, user_fs)
        had_existing = rel_dir.exists() or rel_dir.is_symlink()
        if had_existing:
            os.replace(rel_dir, backup_rel)
        try:
            os.replace(stage_rel, rel_dir)
        except BaseException:
            if had_existing:
                try:
                    os.replace(backup_rel, rel_dir)
                except OSError as rollback_exc:
                    LOGGER.warning(
                        "Failed to roll back release directory '%s': %s",
                        rel_dir, rollback_exc,
                    )
            raise
    if had_existing:
        try:
            if not is_managed_path(backup_rel, user_fs) and not backup_rel.is_dir():
                safe_unlink_managed(backup_rel, user_fs)
            else:
                safe_rmtree(backup_rel, user_fs)
        except OSError as cleanup_exc:
            LOGGER.warning(
                "Installed new release at '%s', but could not remove backup '%s': %s",
                rel_dir, backup_rel, cleanup_exc,
            )


def stage_smoke_and_swap_release(
    rel_dir: Path,
    smoke_tmp_dir: Path,
    populate_fn: Callable[[Path], Any],
    *,
    user_fs: UserHomeFs | None,
    runner: ProcessRunner,
) -> Any:
    """Stages into a sibling dir, runs `--version` smoke check, swaps, and cleans up."""
    stage_rel = make_sibling_temp_path(rel_dir, "stage")
    try:
        ensure_managed_dir(stage_rel, user_fs)
        ensure_managed_dir(stage_rel / "lib", user_fs)
        result = populate_fn(stage_rel)
        smoke_check_staged_launcher(
            stage_rel / "emu-dev-cli", smoke_tmp_dir, runner=runner
        )
        preserve_release_state_files(rel_dir, stage_rel, user_fs=user_fs)
        swap_staged_release_dir(stage_rel, rel_dir, user_fs=user_fs)
        return result
    finally:
        try:
            safe_rmtree(stage_rel, user_fs)
        except (OSError, EmuCliError) as cleanup_exc:
            LOGGER.warning(
                "Could not remove staging directory '%s': %s",
                stage_rel, cleanup_exc,
            )


__all__ = [
    "PRESERVED_RELEASE_STATE_FILES",
    "SMOKE_CHECK_TIMEOUT_SEC",
    "make_sibling_temp_path",
    "preserve_release_state_files",
    "smoke_check_staged_launcher",
    "stage_smoke_and_swap_release",
    "swap_staged_release_dir",
    "validate_release_dir_target",
]
