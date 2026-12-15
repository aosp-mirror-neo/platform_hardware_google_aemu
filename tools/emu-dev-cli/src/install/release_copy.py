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
"""Release package file copying and Bazel runfiles staging helpers."""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
from pathlib import Path
import platform
import shutil
import stat

logger = logging.getLogger(__name__)

RELEASE_SRC_ASSET_EXTENSIONS: tuple[str, ...] = (".py", ".html", ".md", ".css", ".js", ".json")

_WORKFLOW_EXTENSIONS: tuple[str, ...] = (".py", ".md", ".yaml", ".yml", ".html")
_SITE_PACKAGE_HIDDEN_EXTS: tuple[str, ...] = (".py", ".so", ".pyd", ".dll")
_PROTO_SUFFIXES: tuple[str, ...] = ("_pb2.py", "_pb2_grpc.py")


def _chmod_add_bits(path: str, bits: int) -> bool:
    try:
        old_mode = os.stat(path).st_mode
        new_mode = old_mode | bits
        if new_mode == old_mode:
            return False
        os.chmod(path, new_mode)
        return True
    except OSError as exc:
        logger.debug("Ignored chmod error in _chmod_add_bits(%s): %s", path, exc)
        return False


def _make_path_removable(path: str) -> bool:
    changed = False
    parent = os.path.dirname(path)
    if parent and os.path.isdir(parent) and not os.path.islink(parent):
        changed |= _chmod_add_bits(parent, 0o700)
    if not os.path.islink(path):
        bits = 0o700 if os.path.isdir(path) else 0o600
        changed |= _chmod_add_bits(path, bits)
    return changed


def _is_windows_dir_symlink(path: str) -> bool:
    """Returns True for live or broken Windows directory symlinks without following them.

    Inspects `lstat().st_file_attributes` because `os.path.isdir()` returns False on
    broken directory reparse points and True on Windows file symlinks pointing to
    directories. Kept local to preserve `layer_install_dynamic_siblings` isolation
    during cross-version self-update.
    """
    if platform.system().lower() != "windows" or not os.path.islink(path):
        return False
    try:
        attrs = getattr(os.lstat(path), "st_file_attributes", None)
    except OSError:
        return os.path.isdir(path)
    if attrs is not None:
        return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10))
    return os.path.isdir(path)


def _unlink_entry(path: str) -> None:
    """Removes a file or symlink using `os.rmdir` for Windows directory symlinks.

    Win32 `DeleteFileW` (`os.unlink`) fails with `WinError 5` on directory reparse
    points, so Windows requires `RemoveDirectoryW` (`os.rmdir`) instead.
    """
    if _is_windows_dir_symlink(path):
        os.rmdir(path)
    else:
        os.unlink(path)


def _unlink_windows_locked(path: str) -> None:
    old_path = path + ".old"
    try:
        if os.path.exists(old_path) or os.path.islink(old_path):
            _make_path_removable(old_path)
            _unlink_entry(old_path)
    except OSError as exc:
        logger.debug("Ignored error removing stale %s: %s", old_path, exc)
    try:
        os.replace(path, old_path)
    except OSError as exc:
        logger.debug("Ignored error in _unlink_windows_locked(%s): %s", path, exc)


def safe_unlink(path: str) -> None:
    """Best-effort removal of a file or symlink, unlocking read-only or locked Windows paths.

    Logs and suppresses remaining `OSError` failures rather than raising; callers that
    must not write through an unremoved symlink must verify `os.path.islink(path)` afterwards.
    """
    if not os.path.exists(path) and not os.path.islink(path):
        return
    try:
        _unlink_entry(path)
        return
    except PermissionError:
        try:
            _make_path_removable(path)
            _unlink_entry(path)
            return
        except OSError as exc:
            logger.debug("Ignored retry unlink error in safe_unlink(%s): %s", path, exc)
        if platform.system().lower() == "windows":
            _unlink_windows_locked(path)
    except OSError as exc:
        logger.debug("Ignored error in safe_unlink(%s): %s", path, exc)


_MAX_SYMLINK_HOPS: int = 40


def _symlink_chain_visits(src: str, dst_st: os.stat_result) -> bool:
    """Returns True if resolving symlink `src` traverses the entry `dst_st`."""
    cur = src
    for _ in range(_MAX_SYMLINK_HOPS):
        if not os.path.islink(cur):
            return False
        try:
            target = os.readlink(cur)
            cur = target if os.path.isabs(target) else os.path.join(os.path.dirname(cur), target)
            next_st = os.lstat(cur)
        except OSError:
            return False
        if os.path.samestat(next_st, dst_st):
            return True
    return False


def is_same_file_target(src: str, dst: str) -> bool:
    """Returns True when replacing `dst` from `src` would clobber `src` itself."""
    if os.path.abspath(src) == os.path.abspath(dst):
        return True
    try:
        src_st, dst_st = os.lstat(src), os.lstat(dst)
    except OSError:
        return False
    if os.path.samestat(src_st, dst_st):
        return True
    if os.path.islink(dst):
        return _symlink_chain_visits(src, dst_st)
    if not os.path.exists(dst) or not os.path.exists(src):
        return False
    try:
        return os.path.samefile(src, dst)
    except OSError:
        return False


def safe_copy2(src: str, dst: str) -> None:
    """Copies file contents and mode while tolerating sandbox xattr and read-only targets."""
    if is_same_file_target(src, dst):
        return
    if os.path.exists(dst) or os.path.islink(dst):
        safe_unlink(dst)
        if os.path.islink(dst):
            parent_dir = os.path.dirname(os.path.abspath(dst))
            raise PermissionError(
                f"Could not unlink existing symlink '{dst}' before copying '{src}'. "
                f"Check permissions on '{parent_dir}' or remove '{dst}' manually and retry."
            )
    try:
        shutil.copy2(src, dst)
    except PermissionError as exc:
        logger.debug("copy2 %s -> %s failed (%s); falling back to copyfile", src, dst, exc)
        shutil.copyfile(src, dst)
    _chmod_add_bits(dst, 0o600)


def _remove_stale_pyc(root_dir: str) -> None:
    for pyc_path in Path(root_dir).rglob("*.pyc"):
        try:
            pyc_path.unlink()
        except OSError as exc:
            logger.debug("Ignored error removing stale %s: %s", pyc_path, exc)


def _copy_filtered_dir(
    root: str,
    files: list[str],
    dest_dir: str,
    include_file: Callable[[str], bool],
) -> None:
    dir_ready = False
    for fname in files:
        if not include_file(fname):
            continue
        if not dir_ready:
            os.makedirs(dest_dir, exist_ok=True)
            dir_ready = True
        safe_copy2(os.path.join(root, fname), os.path.join(dest_dir, fname))


def _copy_filtered_tree(
    src_root: str,
    dest_root: str,
    include_file: Callable[[str], bool],
) -> None:
    for root, _, files in os.walk(src_root):
        rel_dir = os.path.relpath(root, src_root)
        dest_dir = dest_root if rel_dir == "." else os.path.join(dest_root, rel_dir)
        _copy_filtered_dir(root, files, dest_dir, include_file)


def _is_release_src_asset(fname: str) -> bool:
    if not fname.endswith(RELEASE_SRC_ASSET_EXTENSIONS):
        return False
    return not (fname.startswith("tsconfig") and fname.endswith(".json"))


def copy_src_to_release_lib(src_dir: str, release_lib_dir: str) -> None:
    """Copies source assets, workflows, docs, skills, and harness files into release/lib."""
    os.makedirs(release_lib_dir, exist_ok=True)
    _remove_stale_pyc(release_lib_dir)
    _copy_filtered_tree(src_dir, release_lib_dir, _is_release_src_asset)

    try:
        if os.path.samefile(src_dir, release_lib_dir):
            return
    except OSError:
        pass

    parent_dir = os.path.dirname(src_dir)
    extra_dirs: tuple[tuple[str, Callable[[str], bool]], ...] = (
        ("workflows", lambda fname: fname.endswith(_WORKFLOW_EXTENSIONS)),
        ("docs", lambda fname: fname.endswith(".md")),
        ("skills", lambda fname: fname.endswith(".md")),
        ("harness", lambda _: True),
    )
    for subdir, predicate in extra_dirs:
        src_subdir = os.path.join(parent_dir, subdir)
        if os.path.isdir(src_subdir):
            _copy_filtered_tree(src_subdir, os.path.join(release_lib_dir, subdir), predicate)


def copy_executable(src_path: str, dest_path: str) -> None:
    """Copies an executable to `dest_path` and marks it 0o755 on POSIX hosts."""
    safe_copy2(src_path, dest_path)
    if platform.system().lower() != "windows":
        os.chmod(dest_path, 0o755)


def _runfiles_candidates(built_bin: str) -> list[str]:
    candidates = [built_bin + ".runfiles"]
    if built_bin.endswith("emu-dev-cli"):
        candidates.append(built_bin + "-backend.runfiles")
    elif built_bin.endswith("emu-dev-cli.exe"):
        base_bin = built_bin[:-4]
        candidates.extend((
            base_bin + ".runfiles",
            base_bin + "-backend.exe.runfiles",
            base_bin + "-backend.runfiles",
        ))
    return candidates


def _copy_site_package_entry(item_path: str, dest_item: str) -> None:
    if os.path.exists(dest_item):
        return
    try:
        if os.path.isdir(item_path):
            shutil.copytree(item_path, dest_item, symlinks=False, copy_function=safe_copy2)
        else:
            safe_copy2(item_path, dest_item)
    except OSError as exc:
        logger.debug("Ignored error copying site-package %s -> %s: %s", item_path, dest_item, exc)


def _copy_site_packages(root: str, release_lib_dir: str) -> None:
    for item in os.listdir(root):
        if item.startswith((".", "_")) and not item.endswith(_SITE_PACKAGE_HIDDEN_EXTS):
            continue
        _copy_site_package_entry(os.path.join(root, item), os.path.join(release_lib_dir, item))


def _link_unix_python3(root: str, release_lib_dir: str) -> None:
    py_target = os.path.realpath(os.path.join(root, "python3"))
    py_link = os.path.join(release_lib_dir, "python3")
    try:
        safe_unlink(py_link)
        os.symlink(py_target, py_link)
    except OSError as exc:
        logger.debug("Ignored error symlinking %s -> %s: %s", py_link, py_target, exc)


def _copy_tree_overlay(src_dir: str, dest_dir: str) -> None:
    try:
        shutil.copytree(
            src_dir, dest_dir, symlinks=False, dirs_exist_ok=True, copy_function=safe_copy2
        )
    except OSError as exc:
        logger.debug("Ignored error overlaying %s -> %s: %s", src_dir, dest_dir, exc)


def _link_windows_python_runtime(root: str, release_lib_dir: str) -> None:
    """Symlinks Bazel's Windows Python runtime, falling back to an overlay copy."""
    py_target_dir = os.path.dirname(os.path.realpath(os.path.join(root, "python.exe")))
    py_runtime_link = os.path.join(release_lib_dir, "python_runtime")
    try:
        _remove_existing_path(py_runtime_link)
        os.symlink(py_target_dir, py_runtime_link, target_is_directory=True)
    except OSError as exc:
        logger.debug("Symlinking %s -> %s failed (%s); overlaying copy", py_runtime_link, py_target_dir, exc)
        if os.path.islink(py_runtime_link):
            logger.warning(
                "Refusing to overlay-copy through unremoved symlink %s (%s). "
                "Remove the symlink manually and re-run 'emu-dev-cli install'.",
                py_runtime_link, exc,
            )
            return
        _copy_tree_overlay(py_target_dir, py_runtime_link)


def _copy_proto_files(root: str, files: list[str], release_lib_dir: str) -> None:
    proto_dir = os.path.join(release_lib_dir, "aemu", "proto")
    os.makedirs(proto_dir, exist_ok=True)
    for fname in files:
        if not fname.endswith(_PROTO_SUFFIXES):
            continue
        src_pb = os.path.join(root, fname)
        try:
            safe_copy2(src_pb, os.path.join(release_lib_dir, fname))
            safe_copy2(src_pb, os.path.join(proto_dir, fname))
        except OSError as exc:
            logger.debug("Ignored error copying proto %s: %s", src_pb, exc)


def _copy_perf_probe_apk(root: str, release_lib_dir: str) -> None:
    apks_dir = os.path.join(release_lib_dir, "apks")
    os.makedirs(apks_dir, exist_ok=True)
    src_apk = os.path.join(root, "perf_probe.apk")
    dest_apk = os.path.join(apks_dir, "perf_probe.apk")
    try:
        safe_copy2(src_apk, dest_apk)
    except OSError as exc:
        logger.debug("Ignored error copying %s -> %s: %s", src_apk, dest_apk, exc)


def _stage_runfiles_dir(built_rf: str, release_lib_dir: str) -> None:
    """Walks a Bazel `.runfiles` tree and overlays Bazel's protobuf runtime last.

    Deferring `pb_overlay_dirs` until after the walk ensures Bazel's generated
    protobuf runtime takes precedence over any older copy staged from `site-packages`.
    """
    pb_overlay_dirs: list[str] = []
    for root, _, files in os.walk(built_rf):
        norm_root = root.replace("\\", "/")
        if os.path.basename(root) == "site-packages":
            _copy_site_packages(root, release_lib_dir)
        if norm_root.endswith("/python/google/protobuf"):
            pb_overlay_dirs.append(root)
        if norm_root.endswith("/bin") and "rules_python" in norm_root and "python3" in files:
            _link_unix_python3(root, release_lib_dir)
        if "rules_python" in norm_root and "python.exe" in files and "python3.dll" in files:
            _link_windows_python_runtime(root, release_lib_dir)
        if norm_root.endswith("/protos/aemu-grpc/src/aemu"):
            _copy_tree_overlay(root, os.path.join(release_lib_dir, "aemu"))
        if "/protos/" in norm_root:
            _copy_proto_files(root, files, release_lib_dir)
        if "perf_probe.apk" in files:
            _copy_perf_probe_apk(root, release_lib_dir)

    dest_pb = os.path.join(release_lib_dir, "google", "protobuf")
    for pb_dir in pb_overlay_dirs:
        _copy_tree_overlay(pb_dir, dest_pb)


def stage_launcher_runfiles(built_bin: str, release_lib_dir: str) -> None:
    """Stages Bazel runfiles dependencies (site-packages, Python runtime, protos, APKs)."""
    for built_rf in _runfiles_candidates(built_bin):
        if os.path.exists(built_rf):
            _stage_runfiles_dir(built_rf, release_lib_dir)


def _force_remove_readonly(
    func: Callable[..., object],
    path: str,
    exc_info: tuple[type[BaseException], BaseException, object],
) -> None:
    """`shutil.rmtree` error callback that unlocks read-only dirs and retries deletion.

    Fails fast if `_make_path_removable` changes no bits so recursion always terminates.
    Re-running `os.open`, `os.scandir`, `os.lstat`, or `os.unlink` on a newly unlocked
    directory would fail or skip children, so those errors re-enter recursive removal.
    """
    if isinstance(exc_info[1], FileNotFoundError):
        return
    if func is os.unlink and _is_windows_dir_symlink(path):
        _make_path_removable(path)
        _unlink_entry(path)
        return
    if func is os.unlink and os.path.isdir(path) and not os.path.islink(path):
        _make_path_removable(path)
        _remove_existing_path(path)
        return
    if not _make_path_removable(path):
        raise exc_info[1]
    if func in (os.open, os.scandir):
        shutil.rmtree(path, onerror=_force_remove_readonly)
    elif func is os.lstat:
        _remove_existing_path(path)
    else:
        func(path)


def _remove_existing_path(target_path: str) -> None:
    if not os.path.exists(target_path) and not os.path.islink(target_path):
        return
    if os.path.islink(target_path) or not os.path.isdir(target_path):
        safe_unlink(target_path)
    else:
        shutil.rmtree(target_path, onerror=_force_remove_readonly)


def stage_auxiliary_binary(
    src_path: str | None,
    release_lib_dir: str,
    binary_name: str,
    *,
    copy_runfiles: bool = False,
) -> None:
    """Copies an auxiliary tool binary (and optional `.runfiles` tree) into `release/lib/bin`."""
    if not src_path or not os.path.exists(src_path):
        return
    bin_dir = os.path.join(release_lib_dir, "bin")
    os.makedirs(bin_dir, exist_ok=True)
    dest_path = os.path.join(bin_dir, binary_name)
    copy_executable(src_path, dest_path)

    if not copy_runfiles:
        return
    src_rf = src_path + ".runfiles"
    if not os.path.exists(src_rf):
        return
    dest_rf = dest_path + ".runfiles"
    if is_same_file_target(src_rf, dest_rf):
        return
    try:
        _remove_existing_path(dest_rf)
        shutil.copytree(src_rf, dest_rf, symlinks=True, copy_function=safe_copy2)
    except OSError as exc:
        logger.warning(
            "Failed to stage %s runfiles from %s to %s: %s. "
            "Check permissions or remove '%s' manually and re-run 'emu-dev-cli install'.",
            binary_name, src_rf, dest_rf, exc, dest_rf,
        )


__all__ = [
    "RELEASE_SRC_ASSET_EXTENSIONS",
    "copy_executable",
    "copy_src_to_release_lib",
    "is_same_file_target",
    "safe_copy2",
    "safe_unlink",
    "stage_auxiliary_binary",
    "stage_launcher_runfiles",
]
