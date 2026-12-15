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
"""`PluginBundleFs` adapter routing `~/.gemini` through `UserHomeFs`.

Keeps `~/.gemini/config/plugins/pstack` strictly read-only on all mutating
operations while delegating source-tree reads outside `home_dir` safely.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
from typing import Any

from core.errors import EmuCliError
from install.user_home_posix_ops import (
    is_protected_pstack_parts,
    make_protected_pstack_error,
    split_relative_parts_lexical,
)


@dataclass(frozen=True)
class DuckPluginBundleFs:
    """Fallback shape matching `install.plugin_bundle.PluginBundleFs`."""

    lstat: Callable[[Path], Any]
    readlink: Callable[[Path], str]
    read_bytes: Callable[[Path], bytes]
    listdir: Callable[[Path], list[str]]
    unlink: Callable[[Path], None]
    rmtree: Callable[[Path], None]
    rmdir: Callable[[Path], None]
    write_text: Callable[[Path, str], None]
    copy2: Callable[[Path, Path], object]
    resolve: Callable[[Path], Path]
    mkdir: Callable[[Path], None]
    chmod: Callable[[Path, int], None]


def is_protected_pstack_path(
        home_dir: Path,
        path: Path | str,
        *,
        case_insensitive: bool = (os.name == "nt"),
) -> bool:
    """Returns True iff `path` is at or under `home/.gemini/config/plugins/pstack`."""
    cand = Path(os.fspath(path))
    if not cand.is_absolute():
        return False
    norm_cand = Path(os.path.normpath(str(cand)))
    norm_home = Path(os.path.normpath(str(home_dir)))
    try:
        resolved_home = Path(
            os.path.normpath(str(home_dir.resolve(strict=False))))
    except OSError:
        resolved_home = None
    try:
        parts = split_relative_parts_lexical(
            norm_home,
            norm_cand,
            resolved_home=resolved_home,
            case_insensitive=case_insensitive,
        )
    except EmuCliError:
        return False
    return parts is not None and is_protected_pstack_parts(
        parts, case_insensitive=case_insensitive)


_STDLIB_READ_BYTES = Path.read_bytes


def _default_write_text(path: Path, text: str) -> None:
    Path(path).write_text(text, encoding="utf-8", newline="\n")


def _default_mkdir(path: Path) -> None:
    Path(path).mkdir(parents=True, exist_ok=True)


def _default_resolve(path: Path) -> Path:
    return Path(path).resolve(strict=False)


def build_plugin_bundle_fs_adapter(
    user_fs: Any,
    *,
    bundle_fs_cls: Any = None,
    fallback_fs: Any = None,
    allow_outside_home_writes: bool = True,
) -> Any:
    """Builds a `PluginBundleFs`-compatible adapter backed by `user_fs`.

    Paths inside `user_fs.home_dir` (`contains_path`, lexical) route through
    `user_fs` descriptor-anchored operations. Default out-of-home `read_bytes`
    calls (when `fallback_fs` is `None` or uses `Path.read_bytes`) route
    through `user_fs.read_external_bytes` so elevated `sudo` runs drop
    `euid`/`egid`/supplementary groups before reading plugin sources.
    """
    fb_lstat = fallback_fs.lstat if fallback_fs is not None else os.lstat
    fb_readlink = fallback_fs.readlink if fallback_fs is not None else os.readlink
    if fallback_fs is None or fallback_fs.read_bytes in (
            Path.read_bytes,
            _STDLIB_READ_BYTES,
    ):
        fb_read_bytes = user_fs.read_external_bytes
    else:
        fb_read_bytes = fallback_fs.read_bytes
    fb_listdir = fallback_fs.listdir if fallback_fs is not None else os.listdir
    fb_unlink = fallback_fs.unlink if fallback_fs is not None else os.unlink
    fb_rmtree = fallback_fs.rmtree if fallback_fs is not None else shutil.rmtree
    fb_rmdir = fallback_fs.rmdir if fallback_fs is not None else os.rmdir
    fb_write_text = (fallback_fs.write_text
                     if fallback_fs is not None else _default_write_text)
    fb_copy2 = fallback_fs.copy2 if fallback_fs is not None else shutil.copyfile
    fb_resolve = (fallback_fs.resolve
                  if fallback_fs is not None else _default_resolve)
    fb_mkdir = fallback_fs.mkdir if fallback_fs is not None else _default_mkdir
    fb_chmod = fallback_fs.chmod if fallback_fs is not None else os.chmod

    case_insensitive = (os.name == "nt" or getattr(
        getattr(user_fs, "identity", None), "platform_name", "") == "win32" or
                        type(user_fs).__name__ == "WindowsStandardUserFs")

    def _require_outside(op: str, path: Path) -> None:
        if not allow_outside_home_writes:
            raise EmuCliError(
                f"Refused {op} outside verified home root: {str(path)!r}.",
                error_code="OUTSIDE_HOME_WRITE_REFUSED",
            )

    def _guard_pstack(path: Path) -> None:
        if is_protected_pstack_path(user_fs.home_dir,
                                    path,
                                    case_insensitive=case_insensitive):
            raise make_protected_pstack_error()

    def _read_op(user_fn: Callable[[Path], Any],
                 fb_fn: Callable[[Path], Any]) -> Callable[[Path], Any]:

        def _op(path: Path) -> Any:
            p = Path(path)
            return user_fn(p) if user_fs.contains_path(p) else fb_fn(p)

        return _op

    def _write_op(op_name: str, user_fn: Callable[..., Any],
                  fb_fn: Callable[..., Any]) -> Callable[..., Any]:

        def _op(path: Path, *args: Any) -> Any:
            p = Path(path)
            _guard_pstack(p)
            if user_fs.contains_path(p):
                return user_fn(p, *args)
            _require_outside(op_name, p)
            return fb_fn(p, *args)

        return _op

    def _copy2(src: Path, dst: Path) -> None:
        src_p, dst_p = Path(src), Path(dst)
        _guard_pstack(dst_p)
        if user_fs.contains_path(dst_p):
            user_fs.copy_file(src_p, dst_p)
            return
        _require_outside("copy2", dst_p)
        fb_copy2(src_p, dst_p)

    cls = DuckPluginBundleFs if bundle_fs_cls is None else bundle_fs_cls
    return cls(
        lstat=_read_op(user_fs.lstat, fb_lstat),
        readlink=_read_op(user_fs.readlink, fb_readlink),
        read_bytes=_read_op(user_fs.read_bytes, fb_read_bytes),
        listdir=_read_op(user_fs.listdir, fb_listdir),
        unlink=_write_op("unlink", user_fs.unlink, fb_unlink),
        rmtree=_write_op("rmtree", user_fs.rmtree, fb_rmtree),
        rmdir=_write_op("rmdir", user_fs.rmdir, fb_rmdir),
        write_text=_write_op("write_text", user_fs.atomic_write_text,
                             fb_write_text),
        copy2=_copy2,
        resolve=fb_resolve,
        mkdir=_write_op("mkdir", user_fs.mkdir, fb_mkdir),
        chmod=_write_op("chmod", user_fs.chmod, fb_chmod),
    )
