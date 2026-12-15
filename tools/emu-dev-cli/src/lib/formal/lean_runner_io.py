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
"""Filesystem staging, bounded reads, env, and argv helpers for `LeanRunner`."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
import tempfile
from typing import Final

from core.errors import FormalGateError
from lib.formal.lean_runner_args import check_no_nul, check_sequence_not_scalar

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)


def validate_lean_bin(lean_bin: str | os.PathLike[str]) -> str:
    """Validates caller-supplied `lean` binary path or command name."""
    raw = check_no_nul(os.fspath(lean_bin), field_name="lean_bin")
    cleaned = raw.strip()
    if not cleaned:
        raise FormalGateError(
            "lean_bin must be a non-empty path or command name.",
            remediation="Pass the `lean` executable path supplied by caller.",
            details={"field": "lean_bin"})
    return cleaned


def validate_lean_paths(
    lean_path: Sequence[str | os.PathLike[str]],
    *,
    pathsep: str | None = None,
) -> tuple[str, ...]:
    """Validates and deduplicates `LEAN_PATH` entries."""
    check_sequence_not_scalar(lean_path, field_name="lean_path")
    sep = os.pathsep if pathsep is None else pathsep
    out: list[str] = []
    seen: set[str] = set()
    for idx, entry in enumerate(lean_path):
        raw = check_no_nul(os.fspath(entry), field_name=f"lean_path[{idx}]")
        cleaned = raw.strip()
        if not cleaned or not any(seg.strip() for seg in cleaned.split(sep)):
            raise FormalGateError(
                f"lean_path[{idx}] must contain at least one non-empty "
                "directory segment.",
                remediation="Pass non-empty toolchain `LEAN_PATH` dirs.",
                details={
                    "index": idx,
                    "value": repr(raw)
                })
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _open_read_bounded(path_str: str, *, max_bytes: int,
                       allow_symlinks: bool) -> bytes:
    flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    if hasattr(os, "O_CLOEXEC"):
        flags |= getattr(os, "O_CLOEXEC")
    if hasattr(os, "O_NONBLOCK"):
        flags |= getattr(os, "O_NONBLOCK")
    if not allow_symlinks and hasattr(os, "O_NOFOLLOW"):
        flags |= getattr(os, "O_NOFOLLOW")
    fd = os.open(path_str, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FormalGateError(
                f"Lean spec path is not a regular file: {path_str}",
                remediation="Pass a path to a regular `.lean` source file.",
                details={"path": path_str})
        if st.st_size > max_bytes:
            raise FormalGateError(
                f"Lean spec file {path_str} is too large ({st.st_size} bytes "
                f"> limit {max_bytes} bytes).",
                remediation=f"Keep spec files <= {max_bytes} bytes or raise "
                "`max_spec_bytes`.",
                details={
                    "path": path_str,
                    "size_bytes": st.st_size,
                    "max_bytes": max_bytes,
                })
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise FormalGateError(
                f"Lean spec file {path_str} exceeds max read limit "
                f"({max_bytes} bytes).",
                remediation="Reduce spec size or increase `max_spec_bytes`.",
                details={
                    "path": path_str,
                    "max_bytes": max_bytes
                })
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_lean_spec_file(
    spec_path: str | os.PathLike[str],
    *,
    max_bytes: int,
    allow_symlinks: bool = False,
) -> tuple[str, str]:
    """Reads a UTF-8 `.lean` file with symlink, FIFO, NUL, and size checks."""
    raw = check_no_nul(os.fspath(spec_path), field_name="spec_path")
    if not raw.strip():
        raise FormalGateError(
            "spec_path must be a non-empty `.lean` file path.",
            remediation="Provide a readable path to an existing `.lean` file.",
            details={"field": "spec_path"})
    try:
        lstat_res = os.lstat(raw)
    except FileNotFoundError as exc:
        raise FormalGateError(
            f"Missing Lean spec file: {raw}",
            remediation="Verify the `.lean` file path exists and is readable.",
            details={"path": raw},
            cause=exc) from exc
    except OSError as exc:
        raise FormalGateError(
            f"Cannot stat Lean spec file {raw}: {exc}",
            remediation="Verify directory permissions and path validity.",
            details={"path": raw},
            cause=exc) from exc
    if stat.S_ISLNK(lstat_res.st_mode) and not allow_symlinks:
        raise FormalGateError(
            f"Refusing symlink Lean spec path: {raw}",
            remediation="Copy the `.lean` spec to a regular file instead of "
            "a symlink, or pass `allow_symlinks=True` explicitly.",
            details={"path": raw})
    if stat.S_ISDIR(lstat_res.st_mode):
        raise FormalGateError(
            f"Lean spec path is a directory, not a file: {raw}",
            remediation="Pass the `.lean` file path inside that directory.",
            details={"path": raw})
    if not stat.S_ISLNK(lstat_res.st_mode) and not stat.S_ISREG(
            lstat_res.st_mode):
        raise FormalGateError(
            f"Lean spec path is not a regular file: {raw}",
            remediation="Pass a path to a regular `.lean` source file.",
            details={"path": raw})
    try:
        data = _open_read_bounded(raw,
                                  max_bytes=max_bytes,
                                  allow_symlinks=allow_symlinks)
    except FormalGateError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FormalGateError(
                f"Refusing symlink Lean spec path: {raw}",
                remediation="Use a regular `.lean` file instead of a symlink.",
                details={"path": raw},
                cause=exc) from exc
        raise FormalGateError(
            f"Failed to read Lean spec file {raw}: {exc}",
            remediation="Ensure the `.lean` file is readable UTF-8 text.",
            details={"path": raw},
            cause=exc) from exc
    if b"\x00" in data:
        raise FormalGateError(
            f"Lean spec file {raw} contains NUL byte(s).",
            remediation="Remove binary/NUL data from the `.lean` file.",
            details={"path": raw})
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FormalGateError(
            f"Lean spec file {raw} is not valid UTF-8: {exc}",
            remediation="Save the `.lean` file encoded as UTF-8.",
            details={"path": raw},
            cause=exc) from exc
    if text.startswith("\ufeff"):
        text = text[1:]
    if not text.strip():
        raise FormalGateError(
            f"Lean spec file {raw} is empty.",
            remediation="Add Lean 4 declarations before running `LeanRunner`.",
            details={"path": raw})
    return os.path.abspath(raw), text


def build_lean_env(
    scratch_dir: Path,
    lean_paths: Sequence[str],
    *,
    base_env: Mapping[str, str] | None = None,
    inherit_env_lean_path: bool = False,
    pathsep: str | None = None,
    case_insensitive_env: bool | None = None,
) -> tuple[dict[str, str], str]:
    """Builds subprocess env with `LEAN_PATH=<scratch><sep><toolchain...>`."""
    sep = os.pathsep if pathsep is None else pathsep
    ci = (os.name == "nt"
         ) if case_insensitive_env is None else bool(case_insensitive_env)
    env = dict(os.environ if base_env is None else base_env)
    inherited_values: list[str] = []
    if ci:
        stale_keys = [k for k in env if k.upper() == "LEAN_PATH"]
        for key in stale_keys:
            val = env.pop(key)
            if inherit_env_lean_path and val:
                inherited_values.append(val)
    elif inherit_env_lean_path and env.get("LEAN_PATH"):
        inherited_values.append(env["LEAN_PATH"])
    entries: list[str] = [str(scratch_dir)]
    for item in lean_paths:
        for seg in item.split(sep):
            clean = seg.strip()
            if clean and clean not in entries:
                entries.append(clean)
    for raw_val in inherited_values:
        for seg in raw_val.split(sep):
            clean = seg.strip()
            if clean and clean not in entries:
                entries.append(clean)
    joined = sep.join(entries)
    env["LEAN_PATH"] = joined
    return env, joined


def _relax_tree_permissions(root: Path) -> None:
    """Restores owner-writable bits recursively without raising OSError."""
    try:
        if not root.exists():
            return
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dp = Path(dirpath)
            for dname in dirnames:
                sub = dp / dname
                if not sub.is_symlink():
                    try:
                        os.chmod(sub, 0o700)
                    except OSError:
                        pass
            for fname in filenames:
                fp = dp / fname
                if not fp.is_symlink():
                    try:
                        os.chmod(fp, 0o600)
                    except OSError:
                        pass
    except OSError:
        pass


@contextmanager
def lean_scratch_dir(prefix: str = "lean_oracle_") -> Iterator[Path]:
    """Creates a private temp dir and resets read-only perms on cleanup."""
    with tempfile.TemporaryDirectory(prefix=prefix) as raw_dir:
        root = Path(raw_dir)
        try:
            yield root
        finally:
            _relax_tree_permissions(root)


def stage_lean_file(
    scratch_dir: Path,
    filename: str,
    content: str,
    *,
    read_only: bool = False,
) -> Path:
    """Stages a UTF-8 `.lean` file inside `scratch_dir` safely."""
    dest = scratch_dir / filename
    try:
        dest.write_text(content, encoding="utf-8", newline="\n")
        if read_only:
            os.chmod(dest, 0o400)
    except (OSError, UnicodeEncodeError) as exc:
        raise FormalGateError(
            f"Failed to stage temporary Lean file {dest}: {exc}",
            remediation="Verify temp dir write permissions, disk space, and "
            "valid UTF-8 file contents.",
            details={"filename": filename},
            cause=exc) from exc
    return dest


def build_compile_command(*, lean_bin: str, scratch_dir: Path, spec_file: Path,
                          olean_file: Path, max_heartbeats: int,
                          extra_args: Sequence[str]) -> list[str]:
    """Constructs argv for `SpecCandidate.lean` -> `SpecCandidate.olean`."""
    return [
        lean_bin,
        f"--root={scratch_dir}",
        "-DwarningAsError=true",
        f"-DmaxHeartbeats={max_heartbeats}",
        "-o",
        str(olean_file),
        *extra_args,
        str(spec_file),
    ]


def build_harness_command(*, lean_bin: str, scratch_dir: Path,
                          harness_file: Path, olean_file: Path | None,
                          max_heartbeats: int,
                          extra_args: Sequence[str]) -> list[str]:
    """Constructs argv for executing `_OracleHarness.lean`."""
    cmd = [
        lean_bin,
        f"--root={scratch_dir}",
        "-DwarningAsError=true",
        f"-DmaxHeartbeats={max_heartbeats}",
    ]
    if olean_file is not None:
        cmd.extend(["-o", str(olean_file)])
    cmd.extend(extra_args)
    cmd.append(str(harness_file))
    return cmd


def build_bv_cert_command(*, lean_bin: str, scratch_dir: Path, cert_file: Path,
                          max_heartbeats: int) -> list[str]:
    """Constructs argv for `lean --run _BvCertEnvCheck.lean`."""
    return [
        lean_bin,
        f"--root={scratch_dir}",
        f"-DmaxHeartbeats={max_heartbeats}",
        "--run",
        str(cert_file),
    ]
