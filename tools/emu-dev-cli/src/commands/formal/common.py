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
"""Shared bounded-I/O, Git-provider, and toolchain helpers for `formal` CLI."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import errno
import math
import os
from pathlib import Path
import stat
from typing import Any, Final

from core.context import ExecutionContext
from core.errors import FormalGateError, UsageError
from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    WORKING_TREE_REF,
    WorkingTreeFileProvider,
)
from lib.formal.anchors import FileDiffLineSpans, parse_unified_diff
from lib.formal.receipt_store import normalize_git_oid, strict_json_loads_object
from lib.formal.toolchains import ToolchainResolver
from lib.git_primitives import GitRefSnapshotError

DEFAULT_TEXT_MAX_BYTES: Final[int] = 4 * 1024 * 1024
FORMAL_CACHE_SUBDIR: Final[str] = "formal"
DEFAULT_GIT_DIFF_TIMEOUT_SEC: Final[float] = 30.0
_NOFOLLOW_FLAG: Final[int] = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC_FLAG: Final[int] = getattr(os, "O_CLOEXEC", 0)
_NONBLOCK_FLAG: Final[int] = getattr(os, "O_NONBLOCK", 0)
_BINARY_FLAG: Final[int] = getattr(os, "O_BINARY", 0)

ProviderFactory = Callable[[str, ExecutionContext, bool, str],
                           CommitFileProvider]
ResolverFactory = Callable[
    [ExecutionContext, str | None, tuple[str, ...], bool], ToolchainResolver]


def utc_timestamp_iso() -> str:
    """Returns the current UTC timestamp formatted as RFC 3339 seconds."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_path_str(raw: str | os.PathLike[str], *, label: str) -> str:
    """Validates a non-empty path string free of NUL bytes."""
    text = os.fspath(raw)
    if "\x00" in text or not text.strip():
        raise UsageError(
            f"Invalid {label} path: {text!r}.",
            remediation=
            f"Provide a non-empty path without NUL bytes for {label}.",
        )
    return text.strip()


def default_formal_cache_dir(
    ctx: ExecutionContext,
    override: str | None = None,
) -> Path:
    """Resolves the formal receipt cache directory (`~/.cache/emu-dev-cli/formal`)."""
    if override is not None and override.strip():
        return Path(clean_path_str(override,
                                   label="receipt_cache_dir")).expanduser()
    return ctx.config.cache_dir / FORMAL_CACHE_SUBDIR


def validate_positive_float(
    value: float | None,
    *,
    label: str,
) -> float:
    """Validates a required finite positive numeric value."""
    if (value is None or isinstance(value, bool) or
            not isinstance(value, (int, float)) or not math.isfinite(value) or
            value <= 0):
        raise UsageError(
            f"{label} must be a finite positive number, got {value!r}.",
            remediation=f"Pass a finite value > 0 for {label}.",
        )
    return float(value)


def validate_optional_positive_float(
    value: float | None,
    *,
    label: str,
) -> float | None:
    """Validates an optional finite positive numeric value."""
    if value is None:
        return None
    return validate_positive_float(value, label=label)


def validate_positive_int(
    value: int | None,
    *,
    label: str,
) -> int:
    """Validates a required strictly positive non-bool integer."""
    if (value is None or isinstance(value, bool) or
            not isinstance(value, int) or value <= 0):
        raise UsageError(
            f"{label} must be a positive integer, got {value!r}.",
            remediation=f"Pass a positive integer for {label}.",
        )
    return value


def validate_optional_positive_int(
    value: int | None,
    *,
    label: str,
) -> int | None:
    """Validates an optional strictly positive non-bool integer."""
    if value is None:
        return None
    return validate_positive_int(value, label=label)


def _symlink_input_error(
    path: Path,
    label: str,
    cause: BaseException | None = None,
) -> FormalGateError:
    return FormalGateError(
        f"Refusing symlink for {label}: {path}",
        error_code="INPUT_SYMLINK_REJECTED",
        remediation=f"Pass a regular non-symlink file for {label}.",
        cause=cause,
    )


def _non_regular_input_error(
    path: Path,
    label: str,
    cause: BaseException | None = None,
) -> FormalGateError:
    return FormalGateError(
        f"Expected regular file for {label}, got {path}.",
        error_code="INPUT_NON_REGULAR",
        remediation=f"Pass a regular file path for {label}.",
        cause=cause,
    )


def read_bounded_text_file(
    raw_path: str | os.PathLike[str],
    *,
    label: str,
    max_bytes: int = DEFAULT_TEXT_MAX_BYTES,
    allow_symlink: bool = False,
) -> tuple[Path, str]:
    """Reads a size-capped UTF-8 regular file, refusing symlinks by default."""
    path = Path(clean_path_str(raw_path, label=label)).expanduser()
    # `O_NONBLOCK` keeps a FIFO from blocking `os.open` until a writer appears.
    flags = os.O_RDONLY | _CLOEXEC_FLAG | _BINARY_FLAG | _NONBLOCK_FLAG
    if not allow_symlink:
        flags |= _NOFOLLOW_FLAG
        # Windows has no `O_NOFOLLOW`, so also check the path itself.
        if path.is_symlink():
            raise _symlink_input_error(path, label)
    try:
        fd = os.open(os.fspath(path), flags)
    except FileNotFoundError as exc:
        raise UsageError(
            f"Missing {label} file: {path}",
            remediation=f"Verify that the {label} file exists and is readable.",
            cause=exc,
        ) from exc
    except OSError as exc:
        if not allow_symlink and exc.errno in (
                errno.ELOOP,
                getattr(errno, "EMLINK", -1),
        ):
            raise _symlink_input_error(path, label, exc) from exc
        if exc.errno == errno.ENXIO:
            raise _non_regular_input_error(path, label, exc) from exc
        raise FormalGateError(
            f"Cannot open {label} file {path}: {exc}",
            error_code="INPUT_READ_ERROR",
            remediation=f"Check path permissions and file type for {label}.",
            cause=exc,
        ) from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _non_regular_input_error(path, label)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > max_bytes:
        raise FormalGateError(
            f"{label} file {path} exceeds maximum size of {max_bytes} bytes.",
            error_code="INPUT_TOO_LARGE",
            remediation="Shrink the input file or split it into smaller units.",
        )
    try:
        return path, raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise FormalGateError(
            f"{label} file {path} is not valid UTF-8: {exc}",
            error_code="INPUT_ENCODING_ERROR",
            remediation=f"Re-encode {path} as valid UTF-8 text.",
            cause=exc,
        ) from exc


def parse_strict_json_file(
    raw_path: str | os.PathLike[str],
    *,
    label: str,
    max_bytes: int = DEFAULT_TEXT_MAX_BYTES,
) -> dict[str, Any]:
    """Reads and strictly parses a JSON object file (`allow_nan=False`)."""
    path, text = read_bounded_text_file(raw_path,
                                        label=label,
                                        max_bytes=max_bytes)
    try:
        return strict_json_loads_object(text, label=str(path))
    except ValueError as exc:
        raise UsageError(
            f"Malformed JSON in {label} ({path}): {exc}",
            remediation=f"Fix the JSON object syntax in {path}.",
            cause=exc,
        ) from exc


def open_commit_provider(
    repo_dir: str,
    ctx: ExecutionContext,
    *,
    worktree: bool = False,
    base_ref: str = "HEAD",
) -> GitBlobCommitFileProvider | WorkingTreeFileProvider:
    """Opens a `CommitFileProvider` backed by `ctx.process_runner`."""
    repo_path = Path(clean_path_str(repo_dir, label="repo")).expanduser()
    try:
        if worktree:
            return WorkingTreeFileProvider(
                repo_path,
                runner=ctx.process_runner,
                base_ref=base_ref,
            )
        return GitBlobCommitFileProvider(repo_path, runner=ctx.process_runner)
    except (CommitFileProviderError, GitRefSnapshotError, OSError,
            ValueError) as exc:
        raise FormalGateError(
            f"Failed to open Git repository {repo_path}: {exc}",
            error_code="GIT_PROVIDER_ERROR",
            remediation="Pass a valid `--repo` Git checkout or worktree path.",
            cause=exc,
        ) from exc


def resolve_provider(
    repo_dir: str,
    ctx: ExecutionContext,
    *,
    worktree: bool = False,
    base_ref: str = "HEAD",
    provider_factory: ProviderFactory | None = None,
) -> CommitFileProvider:
    """Resolves a `CommitFileProvider` via injected factory or Git default."""
    if provider_factory is not None:
        return provider_factory(repo_dir, ctx, worktree, base_ref)
    return open_commit_provider(
        repo_dir,
        ctx,
        worktree=worktree,
        base_ref=base_ref,
    )


def resolve_commit_ref(provider: CommitFileProvider, ref: str) -> str:
    """Resolves `ref` to a canonical Git OID or preserves `WORKTREE`."""
    cleaned = ref.strip()
    if not cleaned:
        raise UsageError(
            "Commit reference cannot be empty.",
            remediation="Pass a Git revision (e.g. HEAD) or a commit SHA.",
        )
    if cleaned == WORKING_TREE_REF:
        return WORKING_TREE_REF
    resolver_fn = getattr(provider, "resolve_commit_oid", None)
    if not callable(resolver_fn):
        git_inner = getattr(provider, "git_provider", None)
        resolver_fn = (getattr(git_inner, "resolve_commit_oid", None)
                       if git_inner is not None else None)
    if callable(resolver_fn):
        try:
            return str(resolver_fn(cleaned))
        except CommitFileProviderError as exc:
            raise FormalGateError(
                f"Cannot resolve commit reference {cleaned!r}: {exc}",
                error_code="COMMIT_RESOLUTION_ERROR",
                remediation="Verify the commit ref exists in the local repo.",
                cause=exc,
            ) from exc
    try:
        return normalize_git_oid(cleaned, label="commit")
    except ValueError as exc:
        raise UsageError(
            str(exc),
            remediation="Pass a valid 40/64-hex commit SHA or Git ref.",
            cause=exc,
        ) from exc


def run_git_diff_unified(
        repo_dir: str,
        ctx: ExecutionContext,
        *,
        commit_ref: str = "HEAD",
        base_ref: str = "HEAD",
        worktree: bool = False,
        rel_paths: Sequence[str] = (),
) -> Mapping[str, FileDiffLineSpans]:
    """Generates `-U0` unified diff via `ProcessRunner` and parses line spans."""
    repo_path = Path(clean_path_str(repo_dir, label="repo")).expanduser()
    for ref_label, ref_val in (("commit_ref", commit_ref), ("base_ref",
                                                            base_ref)):
        if not ref_val or ref_val.startswith("-") or "\x00" in ref_val:
            raise UsageError(
                f"Invalid {ref_label} {ref_val!r} for git diff.",
                remediation=f"Pass a valid Git revision for {ref_label}.",
            )
    cleaned_paths: list[str] = []
    for raw_rel in rel_paths:
        if (not isinstance(raw_rel, str) or "\x00" in raw_rel or
                not raw_rel.strip()):
            raise UsageError(
                f"Invalid git diff pathspec: {raw_rel!r}.",
                remediation="Pass non-empty pathspecs without NUL bytes.",
            )
        cleaned_paths.append(raw_rel)
    cmd = [
        "git",
        "--literal-pathspecs",
        "-C",
        os.fspath(repo_path),
        "-c",
        "core.quotePath=false",
    ]
    if worktree:
        cmd.extend(["diff", "--no-ext-diff", "-U0", "-M", base_ref])
    else:
        cmd.extend([
            "diff-tree",
            "--no-commit-id",
            "-p",
            "--no-ext-diff",
            "-U0",
            "-M",
            "--root",
            commit_ref,
        ])
    cmd.append("--")
    if cleaned_paths:
        cmd.extend(cleaned_paths)
    res = ctx.process_runner.run(
        cmd,
        cwd=repo_path,
        timeout_sec=DEFAULT_GIT_DIFF_TIMEOUT_SEC,
        check=False,
        kill_process_group=True,
    )
    if res.timed_out or not res.ok:
        detail = (res.stderr or res.stdout).strip()[:240]
        raise FormalGateError(
            f"Failed running git diff for {repo_path}: rc={res.returncode} "
            f"(timed_out={res.timed_out}) {detail}".strip(),
            error_code="GIT_DIFF_FAILED",
            remediation="Pass an explicit `--diff-file` or verify repo state.",
        )
    return parse_unified_diff(res.stdout)


def build_toolchain_resolver(
    ctx: ExecutionContext,
    *,
    cache_dir: str | None = None,
    workspace_roots: Sequence[str] = (),
    allow_download: bool = False,
) -> ToolchainResolver:
    """Builds a `ToolchainResolver` wired to `ctx.process_runner` and roots."""
    roots: list[str] = []
    seen: set[str] = set()
    for raw in (*workspace_roots, *ctx.config.source_directories.values()):
        val = str(raw or "").strip()
        if val and val not in seen:
            seen.add(val)
            roots.append(val)
    eff_cache = (clean_path_str(cache_dir, label="toolchain_cache_dir")
                 if cache_dir is not None and cache_dir.strip() else None)
    return ToolchainResolver(
        cache_dir=eff_cache,
        workspace_roots=tuple(roots),
        runner=ctx.process_runner,
        allow_download=allow_download,
    )


def resolve_toolchain(
    ctx: ExecutionContext,
    *,
    cache_dir: str | None = None,
    workspace_roots: Sequence[str] = (),
    allow_download: bool = False,
    resolver_factory: ResolverFactory | None = None,
) -> ToolchainResolver:
    """Resolves a `ToolchainResolver` via injected factory or default builder."""
    roots = tuple(workspace_roots)
    if resolver_factory is not None:
        return resolver_factory(ctx, cache_dir, roots, allow_download)
    return build_toolchain_resolver(
        ctx,
        cache_dir=cache_dir,
        workspace_roots=roots,
        allow_download=allow_download,
    )
