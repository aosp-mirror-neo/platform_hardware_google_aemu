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
"""Filesystem primitive wrappers wiring `UserHomeFs` into `installer.py`."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import platform
import shutil

from install.user_home_fs import (
    TargetUserIdentity,
    UserHomeFs,
    create_installer_user_home_fs,
    resolve_target_user_identity,
)

LOGGER = logging.getLogger(__name__)


def resolve_session_user_fs(
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
) -> tuple[TargetUserIdentity, UserHomeFs]:
    """Resolves `(identity, user_fs)` for installer operations."""
    if user_fs is not None:
        return user_fs.identity, user_fs
    ident = (target_identity
             if target_identity is not None else resolve_target_user_identity())
    return ident, create_installer_user_home_fs(ident)


def is_managed_path(path: Path | str, user_fs: UserHomeFs | None) -> bool:
    """Returns True when `path` is routed through `user_fs` containment."""
    if user_fs is None:
        return False
    return user_fs.contains_path(os.path.abspath(os.fspath(path)))


def ensure_managed_dir(
    path: Path | str,
    user_fs: UserHomeFs | None = None,
    *,
    mode: int = 0o755,
) -> None:
    """Creates directory `path` via `user_fs` when contained inside home."""
    path_str = os.fspath(path)
    if is_managed_path(path_str, user_fs):
        assert user_fs is not None
        user_fs.mkdir(os.path.abspath(path_str), mode=mode)
        return
    os.makedirs(path_str, exist_ok=True)


def safe_unlink_direct(path: str) -> None:
    """Unlinks a file or symlink outside `user_fs` home containment."""
    if not os.path.exists(path) and not os.path.islink(path):
        return
    try:
        os.unlink(path)
        return
    except PermissionError:
        try:
            os.chmod(path, 0o600)
            os.unlink(path)
            return
        except OSError:
            pass
        if platform.system().lower() == "windows":
            old_path = path + ".old"
            try:
                if os.path.exists(old_path) or os.path.islink(old_path):
                    os.chmod(old_path, 0o600)
                    os.unlink(old_path)
            except OSError:
                pass
            try:
                os.replace(path, old_path)
                return
            except OSError as exc:
                LOGGER.debug("Ignored error in safe_unlink rename: %s", exc)
    except OSError as exc:
        LOGGER.debug("Ignored error in safe_unlink: %s", exc)


def safe_unlink_managed(path: Path | str,
                        user_fs: UserHomeFs | None = None) -> None:
    """Removes a file/symlink via `user_fs` when contained in `home_dir`."""
    path_str = os.fspath(path)
    if is_managed_path(path_str, user_fs):
        assert user_fs is not None
        try:
            user_fs.unlink(os.path.abspath(path_str))
        except FileNotFoundError:
            return
        return
    safe_unlink_direct(path_str)


def safe_copy_file(
    src: Path | str,
    dst: Path | str,
    user_fs: UserHomeFs | None = None,
    *,
    mode: int | None = None,
) -> None:
    """Copies file `src` to `dst`, using `user_fs` when `dst` is in home."""
    src_str = os.fspath(src)
    dst_str = os.fspath(dst)
    if os.path.abspath(src_str) == os.path.abspath(dst_str):
        return
    if is_managed_path(dst_str, user_fs):
        assert user_fs is not None
        user_fs.copy_file(src_str, os.path.abspath(dst_str), mode=mode)
        return
    if os.path.exists(dst_str) or os.path.islink(dst_str):
        safe_unlink_direct(dst_str)
    try:
        shutil.copy2(src_str, dst_str)
    except PermissionError:
        shutil.copyfile(src_str, dst_str)
    try:
        if mode is not None and platform.system().lower() != "windows":
            os.chmod(dst_str, mode)
        else:
            os.chmod(dst_str, os.stat(dst_str).st_mode | 0o600)
    except OSError as exc:
        LOGGER.debug("Ignored error in safe_copy_file chmod: %s", exc)


def safe_write_text(
    dst: Path | str,
    content: str,
    user_fs: UserHomeFs | None = None,
    *,
    mode: int = 0o644,
) -> None:
    """Writes UTF-8 text atomically via `user_fs` when contained in home."""
    dst_str = os.fspath(dst)
    if is_managed_path(dst_str, user_fs):
        assert user_fs is not None
        user_fs.atomic_write_text(os.path.abspath(dst_str), content, mode=mode)
        return
    parent = os.path.dirname(dst_str)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(dst_str, "w", encoding="utf-8") as handle:
        handle.write(content)


def safe_symlink(
    target: str,
    dst: Path | str,
    user_fs: UserHomeFs | None = None,
    *,
    target_is_directory: bool = False,
) -> None:
    """Atomically creates/replaces symlink `dst -> target`."""
    dst_str = os.fspath(dst)
    if is_managed_path(dst_str, user_fs):
        assert user_fs is not None
        user_fs.create_symlink(
            os.path.abspath(dst_str),
            target,
            target_is_directory=target_is_directory,
        )
        return
    if os.path.exists(dst_str) or os.path.islink(dst_str):
        safe_unlink_direct(dst_str)
    os.symlink(target, dst_str, target_is_directory=target_is_directory)


def safe_rmtree(path: Path | str, user_fs: UserHomeFs | None = None) -> None:
    """Removes a directory tree or symlink without following links."""
    path_str = os.fspath(path)
    if is_managed_path(path_str, user_fs):
        assert user_fs is not None
        user_fs.rmtree(os.path.abspath(path_str))
        return
    if os.path.islink(path_str):
        safe_unlink_direct(path_str)
    elif os.path.exists(path_str):
        shutil.rmtree(
            path_str,
            onerror=lambda func, p, _: (os.chmod(p, 0o600), func(p)),
        )


def safe_copytree(
    src_dir: Path | str,
    dst_dir: Path | str,
    user_fs: UserHomeFs | None = None,
    *,
    symlinks: bool = False,
    dirs_exist_ok: bool = False,
) -> None:
    """Recursively copies `src_dir` to `dst_dir` via `user_fs` when in home."""
    src_str = os.fspath(src_dir)
    dst_str = os.fspath(dst_dir)
    if is_managed_path(dst_str, user_fs):
        assert user_fs is not None
        user_fs.copytree(
            src_str,
            os.path.abspath(dst_str),
            symlinks=symlinks,
            dirs_exist_ok=dirs_exist_ok,
        )
        return
    shutil.copytree(
        src_str,
        dst_str,
        symlinks=symlinks,
        dirs_exist_ok=dirs_exist_ok,
        copy_function=lambda s, d: safe_copy_file(s, d, None),
    )


def proc_pid_matches_uid(scan_root: Path, pid: int, target_uid: int) -> bool:
    """Returns True iff `/proc/<pid>` stat entry is owned by `target_uid`."""
    try:
        return os.stat(scan_root / str(pid)).st_uid == target_uid
    except OSError:
        return False


def collect_skill_candidates(
    source_dir: str | None,
    installer_file: str,
    home_dir: str,
    ws_skill_path: Path | None,
) -> list[str]:
    """Builds ordered candidate `SKILL.md` paths for `install_skill`."""
    cands: list[str] = []
    if source_dir:
        cands.append(
            os.path.join(
                source_dir,
                "hardware",
                "google",
                "aemu",
                "tools",
                "emu-dev-cli",
                "skills",
                "SKILL.md",
            ))
        cands.append(os.path.join(source_dir, "skills", "SKILL.md"))
    inst_dir = os.path.dirname(os.path.abspath(installer_file))
    pkg_dir = os.path.dirname(inst_dir)
    cands.extend([
        os.path.join(os.path.dirname(pkg_dir), "skills", "SKILL.md"),
        os.path.join(pkg_dir, "skills", "SKILL.md"),
        os.path.join(home_dir, ".android", "emu-dev-cli", "skills", "SKILL.md"),
        os.path.join(home_dir, ".android", "emu-dev-cli", "lib", "skills",
                     "SKILL.md"),
    ])
    if ws_skill_path:
        cands.append(str(ws_skill_path))
    return cands


def _read_external_skill_text(cand: str, user_fs: UserHomeFs | None) -> str:
    """Reads an external `SKILL.md` candidate, dropping creds via `user_fs`."""
    if user_fs is not None:
        return user_fs.read_external_bytes(cand).decode("utf-8")
    return Path(cand).read_bytes().decode("utf-8")


def read_first_skill_content(
    candidates: list[str],
    user_fs: UserHomeFs | None = None,
) -> str | None:
    """Reads UTF-8 text of the first existing `SKILL.md` candidate."""
    for cand in candidates:
        if not cand:
            continue
        try:
            if is_managed_path(cand, user_fs):
                assert user_fs is not None
                return user_fs.read_bytes(os.path.abspath(cand)).decode("utf-8")
            return _read_external_skill_text(cand, user_fs)
        except (OSError, UnicodeDecodeError) as exc:
            LOGGER.debug("Could not read skill from %s: %s", cand, exc)
    return None


def reconcile_plugin_asset(
    plugin_loader: object,
    dest_str: str,
    rel_dir: str,
    source_dir: str | None,
    target_plugin_dir: Path | None,
    home_dir: Path,
    fs_adapter: object,
    restart_fn: object,
    *,
    pstack_skills: str | None = None,
) -> dict:
    """Executes fresh `aemu-harness` install and optional sidecar restart."""
    installed_lib = os.path.join(rel_dir, "lib")
    try:
        plugin_mod = plugin_loader(rel_dir)  # type: ignore[operator]
        plugin_dest = (Path(target_plugin_dir) if target_plugin_dir is not None
                       else plugin_mod.get_default_plugin_dest_dir(
                           home_dir=home_dir))
        extra = ({"pstack_skills": pstack_skills}
                 if pstack_skills is not None else {})
        report = plugin_mod.install_harness_plugin(
            target_dir=plugin_dest,
            source_plugin_dir=source_dir,
            cli_command=dest_str or None,
            cli_src_dir=installed_lib if os.path.isdir(installed_lib) else None,
            fs=fs_adapter,
            **extra,
        )
        if report.get("installed") and report.get("plugin_dir"):
            report[
                "restarted_sidecar_pids"] = restart_fn(  # type: ignore[operator]
                    Path(report["plugin_dir"]))
        return report
    except Exception as exc:
        LOGGER.warning("Could not install harness plugin: %s", exc)
        return {"installed": False, "error": f"{type(exc).__name__}: {exc}"}
