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
"""Release asset & Bazel runfiles extraction routed through `UserHomeFs`."""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
import platform
import sys

from install.installer_fs_ops import (
    ensure_managed_dir,
    safe_copy_file,
    safe_copytree,
    safe_rmtree,
    safe_symlink,
    safe_unlink_managed,
)
from install.resource_monitor_bundle import built_runfiles_candidates
from install.user_home_fs import UserHomeFs

LOGGER = logging.getLogger(__name__)


def _copy_filtered_tree(
    src_root: str,
    dst_root: str,
    extensions: tuple[str, ...] | None,
    user_fs: UserHomeFs | None,
    *,
    exclude_fn: Callable[[str], bool] | None = None,
) -> None:
    if not os.path.isdir(src_root):
        return
    for root, _, files in os.walk(src_root):
        for fname in files:
            if extensions is not None and not fname.endswith(extensions):
                continue
            if exclude_fn is not None and exclude_fn(fname):
                continue
            rel = os.path.relpath(os.path.join(root, fname), src_root)
            dest_f = os.path.join(dst_root, rel)
            ensure_managed_dir(os.path.dirname(dest_f), user_fs)
            src_f = os.path.join(root, fname)
            if os.path.abspath(src_f) != os.path.abspath(dest_f):
                safe_copy_file(src_f, dest_f, user_fs)


def copy_src_tree_to_release_lib(
    src_dir: str,
    release_lib_dir: str,
    asset_extensions: tuple[str, ...],
    user_fs: UserHomeFs | None = None,
) -> None:
    """Copies Python sources, workflows, docs, skills, and harness assets."""
    ensure_managed_dir(release_lib_dir, user_fs)
    for root, _, files in os.walk(release_lib_dir, followlinks=False):
        for fname in files:
            if fname.endswith(".pyc"):
                try:
                    safe_unlink_managed(os.path.join(root, fname), user_fs)
                except OSError as exc:
                    LOGGER.debug("Ignored stale .pyc removal error: %s", exc)

    _copy_filtered_tree(
        src_dir,
        release_lib_dir,
        asset_extensions,
        user_fs,
        exclude_fn=lambda f: f.startswith("tsconfig") and f.endswith(".json"),
    )

    if os.path.abspath(src_dir) == os.path.abspath(release_lib_dir):
        return
    parent_dir = os.path.dirname(src_dir)
    _copy_filtered_tree(
        os.path.join(parent_dir, "workflows"),
        os.path.join(release_lib_dir, "workflows"),
        (".py", ".md", ".yaml", ".yml", ".html"),
        user_fs,
    )
    for subdir in ("docs", "skills"):
        _copy_filtered_tree(
            os.path.join(parent_dir, subdir),
            os.path.join(release_lib_dir, subdir),
            (".md",),
            user_fs,
        )
    _copy_filtered_tree(
        os.path.join(parent_dir, "harness"),
        os.path.join(release_lib_dir, "harness"),
        None,
        user_fs,
    )


def _copy_site_packages_dir(root: str, release_lib_dir: str,
                            user_fs: UserHomeFs | None) -> None:
    for item in os.listdir(root):
        if item.startswith((".", "_")) and not item.endswith(
            (".py", ".so", ".pyd", ".dll")):
            continue
        item_path = os.path.join(root, item)
        dest_item = os.path.join(release_lib_dir, item)
        if os.path.exists(dest_item):
            continue
        try:
            if os.path.isdir(item_path):
                safe_copytree(item_path, dest_item, user_fs, symlinks=False)
            else:
                safe_copy_file(item_path, dest_item, user_fs)
        except OSError as exc:
            LOGGER.debug("Runfiles site-pkg skip: %s", exc)


def _link_windows_python_runtime(root: str, release_lib_dir: str,
                                 user_fs: UserHomeFs | None) -> None:
    py_target_dir = os.path.dirname(
        os.path.realpath(os.path.join(root, "python.exe")))
    py_link = os.path.join(release_lib_dir, "python_runtime")
    try:
        if os.path.islink(py_link):
            safe_unlink_managed(py_link, user_fs)
        elif os.path.exists(py_link):
            safe_rmtree(py_link, user_fs)
        safe_symlink(py_target_dir, py_link, user_fs, target_is_directory=True)
    except OSError:
        try:
            safe_copytree(
                py_target_dir,
                py_link,
                user_fs,
                symlinks=False,
                dirs_exist_ok=True,
            )
        except OSError as exc:
            LOGGER.debug("Runfiles python_runtime skip: %s", exc)


def extract_built_runfiles(
    built_bin: str,
    release_lib_dir: str,
    user_fs: UserHomeFs | None = None,
) -> None:
    """Extracts runfiles artifacts (site-packages, protobuf, python, apk)."""
    rf_candidates = built_runfiles_candidates(built_bin)

    for built_rf in rf_candidates:
        if not os.path.exists(built_rf):
            continue
        pb_overlay_dirs: list[str] = []
        for root, _, files in os.walk(built_rf):
            norm_root = root.replace("\\", "/")
            if os.path.basename(root) == "site-packages":
                _copy_site_packages_dir(root, release_lib_dir, user_fs)
            if norm_root.endswith("/python/google/protobuf"):
                pb_overlay_dirs.append(root)
            if norm_root.endswith(
                    "/bin"
            ) and "rules_python" in norm_root and "python3" in files:
                py_target = os.path.realpath(os.path.join(root, "python3"))
                try:
                    safe_symlink(
                        py_target,
                        os.path.join(release_lib_dir, "python3"),
                        user_fs,
                    )
                except OSError as exc:
                    LOGGER.debug("Runfiles python3 link error: %s", exc)
            if "rules_python" in norm_root and "python.exe" in files and "python3.dll" in files:
                _link_windows_python_runtime(root, release_lib_dir, user_fs)
            if norm_root.endswith("/protos/aemu-grpc/src/aemu"):
                try:
                    safe_copytree(
                        root,
                        os.path.join(release_lib_dir, "aemu"),
                        user_fs,
                        symlinks=False,
                        dirs_exist_ok=True,
                    )
                except OSError as exc:
                    LOGGER.debug("Runfiles aemu grpc copy skip: %s", exc)
            if "/protos/" in norm_root:
                proto_dir = os.path.join(release_lib_dir, "aemu", "proto")
                ensure_managed_dir(proto_dir, user_fs)
                for fname in files:
                    if fname.endswith(("_pb2.py", "_pb2_grpc.py")):
                        src_pb = os.path.join(root, fname)
                        try:
                            safe_copy_file(src_pb,
                                           os.path.join(release_lib_dir, fname),
                                           user_fs)
                            safe_copy_file(src_pb,
                                           os.path.join(proto_dir,
                                                        fname), user_fs)
                        except OSError as exc:
                            LOGGER.debug("Runfiles proto skip: %s", exc)
            if "perf_probe.apk" in files:
                apks_dir = os.path.join(release_lib_dir, "apks")
                ensure_managed_dir(apks_dir, user_fs)
                try:
                    safe_copy_file(
                        os.path.join(root, "perf_probe.apk"),
                        os.path.join(apks_dir, "perf_probe.apk"),
                        user_fs,
                    )
                except OSError as exc:
                    LOGGER.debug("Runfiles apk skip: %s", exc)
        for pb_dir in pb_overlay_dirs:
            try:
                safe_copytree(
                    pb_dir,
                    os.path.join(release_lib_dir, "google", "protobuf"),
                    user_fs,
                    symlinks=False,
                    dirs_exist_ok=True,
                )
            except OSError as exc:
                LOGGER.debug("Runfiles protobuf overlay skip: %s", exc)


def install_companion_binary(
    src_path: str,
    release_lib_dir: str,
    exe_name: str,
    user_fs: UserHomeFs | None = None,
    *,
    include_runfiles: bool = False,
) -> None:
    """Stages a compiled companion tool (e.g. `advisor`/`crashreport`)."""
    bin_dir = os.path.join(release_lib_dir, "bin")
    ensure_managed_dir(bin_dir, user_fs)
    dest = os.path.join(bin_dir, exe_name)
    is_win = platform.system().lower() == "windows"
    safe_copy_file(src_path, dest, user_fs, mode=None if is_win else 0o755)
    if not include_runfiles:
        return
    rf_src = src_path + ".runfiles"
    rf_dest = dest + ".runfiles"
    if not os.path.exists(rf_src):
        return
    if os.path.exists(rf_dest) or os.path.islink(rf_dest):
        safe_rmtree(rf_dest, user_fs)
    try:
        safe_copytree(rf_src, rf_dest, user_fs, symlinks=True)
    except OSError as exc:
        sys.stderr.write(f"⚠️ Warning: Failed to copy advisor runfiles from "
                         f"{rf_src} to {rf_dest}: {exc}\n")
