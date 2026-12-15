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
"""Backend resolution and execution helpers for `emu-dev-cli monitor`."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
from dataclasses import dataclass
import importlib.util
import logging
import os
from pathlib import Path
import shutil
import signal
import sys
import threading
from typing import Any, Literal

from core.errors import ExecutionError, UsageError
from core.process import ProcessResult, ProcessRunner, why_not_runnable
from lib.source_config import get_all_source_directories

LOGGER = logging.getLogger(__name__)

ENV_RESOURCE_MONITOR_BIN = "AEMU_RESOURCE_MONITOR_BIN"
MONITOR_SCRIPT_NAME = "emulator_resource_monitor.py"
BUNDLED_MONITOR_REL_PATH: tuple[str, str] = ("tools", MONITOR_SCRIPT_NAME)
RUST_BINARY_NAMES: tuple[str, ...] = (
    ("emulator-resource-monitor.exe",)
    if os.name == "nt"
    else ("emulator-resource-monitor",)
)
_WORKSPACE_RUST_BIN_NAMES: tuple[str, ...] = (
    ("rust.exe", "emulator-resource-monitor.exe")
    if os.name == "nt"
    else ("rust", "emulator-resource-monitor")
)
_WORKSPACE_MONITOR_REL_DIR = (
    Path("hardware") / "google" / "aemu" / "tools" / "android_emulator_resource_monitor"
)
_AEMU_MONITOR_REL_DIR = Path("tools") / "android_emulator_resource_monitor"
_RUNFILES_PYTHON_REL_PATH = (
    Path("tools") / "android_emulator_resource_monitor" / "python" / MONITOR_SCRIPT_NAME
)

DEFAULT_SNAPSHOT_TIMEOUT_SEC = 60.0
RECORD_TIMEOUT_GRACE_SEC = 60.0
BACKEND_CHOICES: tuple[str, ...] = ("auto", "rust", "python")
_ARGS_SEPARATOR = "--"


@dataclass(frozen=True)
class ResolvedMonitorBackend:
    """Resolved resource monitor executable or script and child environment."""

    kind: Literal["rust", "python", "override"]
    argv_prefix: tuple[str, ...]
    source_path: str
    env: Mapping[str, str] | None = None


def _find_psutil_site_packages() -> str | None:
    """Returns the parent site-packages directory hosting `psutil`, if found."""
    try:
        spec = importlib.util.find_spec("psutil")
    except (ImportError, ValueError, OSError) as exc:
        LOGGER.debug("Could not locate psutil module spec: %s", exc)
        return None
    if spec is None:
        return None
    if spec.submodule_search_locations:
        first_loc = next(iter(spec.submodule_search_locations), None)
        if first_loc:
            return str(Path(first_loc).resolve().parent)
    if spec.origin:
        origin_path = Path(spec.origin).resolve()
        return str(origin_path.parent.parent if origin_path.name == "__init__.py" else origin_path.parent)
    return None


def _build_python_child_env(
    environ: Mapping[str, str],
    release_lib_dir: Path | None,
    *,
    psutil_root_finder: Callable[[], str | None] = _find_psutil_site_packages,
) -> dict[str, str] | None:
    """Prepends bundled `psutil` and release lib paths onto child `PYTHONPATH`."""
    extra_paths: list[str] = []
    psutil_dir = psutil_root_finder()
    if psutil_dir:
        extra_paths.append(psutil_dir)
    if release_lib_dir is not None and release_lib_dir.is_dir():
        extra_paths.append(str(release_lib_dir))
    if not extra_paths:
        return None
    existing = [p for p in environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    merged = list(dict.fromkeys((*extra_paths, *existing)))
    child_env = dict(environ)
    child_env["PYTHONPATH"] = os.pathsep.join(merged)
    return child_env


def is_workspace_rust_binary_fresh(binary_path: Path, rust_dir: Path) -> bool:
    """Returns True when `binary_path` is runnable and at least as new as Rust sources."""
    if why_not_runnable(str(binary_path)) is not None:
        return False
    cargo_toml, src_dir = rust_dir / "Cargo.toml", rust_dir / "src"
    if not cargo_toml.is_file() or not src_dir.is_dir():
        return False
    rs_files = [p for p in src_dir.rglob("*.rs") if p.is_file()]
    if not rs_files:
        return False
    source_files = [cargo_toml, *rs_files]
    for optional in (rust_dir / "Cargo.lock", rust_dir / "build.rs"):
        if optional.is_file():
            source_files.append(optional)
    try:
        bin_mtime = binary_path.stat().st_mtime
        return bin_mtime >= max(p.stat().st_mtime for p in source_files)
    except OSError as exc:
        LOGGER.debug("Could not stat Rust binary '%s' or sources in '%s': %s", binary_path, rust_dir, exc)
        return False


def _default_runfiles_roots(environ: Mapping[str, str], module_path: Path) -> list[Path]:
    """Discovers Bazel runfiles root directories from env vars and `module_path`."""
    roots: list[Path] = []
    for env_key in ("RUNFILES_DIR", "TEST_SRCDIR"):
        raw = environ.get(env_key, "").strip()
        if raw and (cand := Path(raw)).is_dir() and cand not in roots:
            roots.append(cand)
    runfiles_ancestor = next(
        (p for p in module_path.absolute().parents if p.name.endswith(".runfiles") and p.is_dir()),
        None,
    )
    if runfiles_ancestor is not None and runfiles_ancestor not in roots:
        roots.append(runfiles_ancestor)
    return roots


def _sibling_monitor_dir(module_path: Path) -> Path | None:
    """Returns sibling `tools/android_emulator_resource_monitor` if `module_path` is in-tree."""
    resolved = module_path.resolve()
    if len(resolved.parents) < 4:
        return None
    if resolved.parents[2].name == "emu-dev-cli" and resolved.parents[3].name == "tools":
        cand = resolved.parents[3] / "android_emulator_resource_monitor"
        return cand if cand.is_dir() else None
    return None


def _collect_monitor_dirs(
    module_path: Path,
    workspace_roots: Sequence[str | os.PathLike[str]] | None,
) -> list[Path]:
    """Collects unique candidate `android_emulator_resource_monitor` source directories."""
    dirs: list[Path] = []

    def _add(cand: Path) -> None:
        if cand.is_dir() and (resolved := cand.resolve()) not in dirs:
            dirs.append(resolved)

    if (sibling := _sibling_monitor_dir(module_path)) is not None:
        _add(sibling)
    roots = (
        [Path(os.fspath(r)) for r in workspace_roots]
        if workspace_roots is not None
        else [Path(r) for r in get_all_source_directories()]
    )
    for root in roots:
        _add(root / _WORKSPACE_MONITOR_REL_DIR)
        _add(root / _AEMU_MONITOR_REL_DIR)
    return dirs


def _list_subdirs(directory: Path) -> list[Path]:
    """Returns sorted direct subdirectories of `directory`, or [] on OSError."""
    try:
        return sorted((p for p in directory.iterdir() if p.is_dir()), key=lambda p: p.name)
    except OSError:
        return []


def _iter_runfiles_bases(root: Path) -> Iterator[Path]:
    """Yields `root`, direct child repo dirs, and Bzlmod `external/*` dirs."""
    if not root.is_dir():
        return
    yield root
    for child in _list_subdirs(root):
        yield child
        if (ext_dir := child / "external").is_dir():
            yield from _list_subdirs(ext_dir)


def _find_python_in_runfiles(runfiles_roots: Sequence[Path]) -> Path | None:
    """Locates the bundled Python monitor script inside Bazel runfiles."""
    candidates = (
        base / _RUNFILES_PYTHON_REL_PATH
        for root in runfiles_roots
        for base in _iter_runfiles_bases(root)
    )
    return next(
        (c for c in candidates if why_not_runnable(str(c), allow_python_script=True) is None),
        None,
    )


def _resolve_override(
    override: str,
    backend: str,
    py_exe: str,
    env: Mapping[str, str],
    release_lib_path: Path | None,
    psutil_root_finder: Callable[[], str | None],
) -> ResolvedMonitorBackend:
    """Validates and resolves an explicit `AEMU_RESOURCE_MONITOR_BIN` override."""
    if (problem := why_not_runnable(override, allow_python_script=True)) is not None:
        raise ExecutionError(
            f"{ENV_RESOURCE_MONITOR_BIN} is set to '{override}', which {problem}.",
            remediation=(
                f"Point {ENV_RESOURCE_MONITOR_BIN} at a runnable resource monitor "
                "binary or readable .py script, or unset it to use automatic discovery."
            ),
        )
    is_py = override.lower().endswith(".py")
    if backend == "python" and not is_py:
        raise ExecutionError(
            f"--backend python conflicts with {ENV_RESOURCE_MONITOR_BIN}='{override}' (not a .py script).",
            remediation=f"Unset {ENV_RESOURCE_MONITOR_BIN}, point it at a .py script, or pass --backend auto.",
        )
    if backend == "rust" and is_py:
        raise ExecutionError(
            f"--backend rust conflicts with {ENV_RESOURCE_MONITOR_BIN}='{override}' (Python script).",
            remediation=f"Unset {ENV_RESOURCE_MONITOR_BIN}, point it at a Rust binary, or pass --backend auto.",
        )
    abs_override = os.path.abspath(override)
    if is_py:
        child_env = _build_python_child_env(env, release_lib_path, psutil_root_finder=psutil_root_finder)
        return ResolvedMonitorBackend("override", (py_exe, abs_override), abs_override, child_env)
    return ResolvedMonitorBackend("override", (abs_override,), abs_override)


def _diagnose_workspace_rust_binary(binary_path: Path, rust_dir: Path) -> tuple[str, str] | None:
    """Returns `(message, remediation)` when `binary_path` cannot be used, else `None`."""
    if (problem := why_not_runnable(str(binary_path))) is not None:
        return (
            f"Workspace Rust resource monitor binary '{binary_path}' {problem}.",
            f"Fix permissions or replace '{binary_path}', or pass --backend python.",
        )
    cargo_toml, src_dir = rust_dir / "Cargo.toml", rust_dir / "src"
    if not cargo_toml.is_file() or not src_dir.is_dir() or not any(p.is_file() for p in src_dir.rglob("*.rs")):
        return (
            f"Cannot verify freshness of workspace Rust binary '{binary_path}' because sources in '{rust_dir}' are missing.",
            f"Set {ENV_RESOURCE_MONITOR_BIN}='{binary_path}' to run it explicitly, or pass --backend python.",
        )
    if not is_workspace_rust_binary_fresh(binary_path, rust_dir):
        return (
            f"Workspace Rust resource monitor binary '{binary_path}' is older than sources in '{rust_dir}'.",
            f"Rebuild it with `cargo build --release --manifest-path {cargo_toml}`, or pass --backend python.",
        )
    return None


def _try_resolve_rust(
    backend: str,
    env: Mapping[str, str],
    environ_passed: bool,
    release_lib_path: Path | None,
    monitor_dirs: Sequence[Path],
    searched: list[str],
) -> ResolvedMonitorBackend | None:
    """Searches installed, PATH, and fresh workspace Rust binaries."""
    release_bins = (
        [release_lib_path / "bin" / name for name in RUST_BINARY_NAMES]
        if release_lib_path is not None
        else []
    )
    for cand in release_bins:
        searched.append(str(cand))
        if why_not_runnable(str(cand)) is None:
            resolved = str(cand.resolve())
            return ResolvedMonitorBackend("rust", (resolved,), resolved)
    search_path = env.get("PATH", "") if environ_passed else None
    for name in RUST_BINARY_NAMES:
        if found := shutil.which(name, path=search_path):
            resolved = os.path.abspath(found)
            return ResolvedMonitorBackend("rust", (resolved,), resolved)
    searched.append(f"PATH ({', '.join(RUST_BINARY_NAMES)})")

    workspace_candidates = [
        (mon_dir / "rust", mon_dir / "rust" / "target" / "release" / bin_name)
        for mon_dir in monitor_dirs
        for bin_name in _WORKSPACE_RUST_BIN_NAMES
    ]
    rejected_rust: tuple[str, str] | None = None
    for rust_dir, cand in workspace_candidates:
        searched.append(str(cand))
        if not cand.exists():
            continue
        issue = _diagnose_workspace_rust_binary(cand, rust_dir)
        if issue is None:
            resolved = str(cand.resolve())
            return ResolvedMonitorBackend("rust", (resolved,), resolved)
        LOGGER.debug("Skipping workspace Rust monitor binary '%s': %s", cand, issue[0])
        rejected_rust = rejected_rust or issue

    if backend == "rust":
        if rejected_rust is not None:
            raise ExecutionError(rejected_rust[0], remediation=rejected_rust[1])
        raise ExecutionError(
            "No Rust resource monitor binary was found (searched: " + "; ".join(searched) + ").",
            remediation=(
                "Build the Rust monitor with `cargo build --release` under "
                f"`tools/android_emulator_resource_monitor/rust`, set {ENV_RESOURCE_MONITOR_BIN}, "
                "or pass --backend python."
            ),
        )
    return None


def resolve_monitor_backend(
    backend: str = "auto",
    *,
    environ: Mapping[str, str] | None = None,
    python_executable: str | None = None,
    release_lib_dir: str | os.PathLike[str] | None = None,
    workspace_roots: Sequence[str | os.PathLike[str]] | None = None,
    runfiles_roots: Sequence[str | os.PathLike[str]] | None = None,
    module_path: str | os.PathLike[str] | None = None,
    psutil_root_finder: Callable[[], str | None] = _find_psutil_site_packages,
) -> ResolvedMonitorBackend:
    """Resolves the resource monitor backend according to `backend` (`auto|rust|python`)."""
    if backend not in BACKEND_CHOICES:
        raise UsageError(
            f"Unsupported resource monitor backend '{backend}'.",
            remediation=f"Use one of: {', '.join(BACKEND_CHOICES)}.",
        )
    env = os.environ if environ is None else environ
    py_exe = python_executable or sys.executable
    mod_path = Path(__file__) if module_path is None else Path(os.fspath(module_path))
    if release_lib_dir is not None:
        release_lib_path: Path | None = Path(os.fspath(release_lib_dir))
    elif len(mod_path.resolve().parents) >= 2:
        release_lib_path = mod_path.resolve().parents[1]
    else:
        release_lib_path = None

    if override := env.get(ENV_RESOURCE_MONITOR_BIN, "").strip():
        return _resolve_override(override, backend, py_exe, env, release_lib_path, psutil_root_finder)

    searched: list[str] = []
    monitor_dirs = _collect_monitor_dirs(mod_path, workspace_roots)
    if backend in ("auto", "rust"):
        rust_hit = _try_resolve_rust(
            backend, env, environ is not None, release_lib_path, monitor_dirs, searched
        )
        if rust_hit is not None:
            return rust_hit

    python_candidates: list[Path] = []
    if release_lib_path is not None:
        python_candidates.append(release_lib_path.joinpath(*BUNDLED_MONITOR_REL_PATH))
    rf_roots = (
        [Path(os.fspath(r)) for r in runfiles_roots]
        if runfiles_roots is not None
        else _default_runfiles_roots(env, mod_path)
    )
    if (rf_script := _find_python_in_runfiles(rf_roots)) is not None:
        python_candidates.append(rf_script)
    elif rf_roots:
        searched.extend(str(r / _RUNFILES_PYTHON_REL_PATH) for r in rf_roots)
    python_candidates.extend(mon_dir / "python" / MONITOR_SCRIPT_NAME for mon_dir in monitor_dirs)

    for cand in python_candidates:
        searched.append(str(cand))
        if why_not_runnable(str(cand), allow_python_script=True) is None:
            resolved_script = str(cand.resolve())
            child_env = _build_python_child_env(env, release_lib_path, psutil_root_finder=psutil_root_finder)
            return ResolvedMonitorBackend("python", (py_exe, resolved_script), resolved_script, child_env)

    raise ExecutionError(
        "Android Emulator Resource Monitor was not found (searched: " + "; ".join(searched) + ").",
        remediation=(
            f"Run `emu-dev-cli update` to bundle the resource monitor, set {ENV_RESOURCE_MONITOR_BIN} "
            "to a monitor binary or script, or run from an `emu-main-next` / `aemu` checkout."
        ),
    )


def _has_format_flag(monitor_args: Sequence[str]) -> bool:
    """Returns True when `-f` / `--format` (including `-1f...`) appears before `--`."""
    for arg in monitor_args:
        if arg == _ARGS_SEPARATOR:
            return False
        if arg in ("-f", "--format") or arg.startswith(("--format=", "-f=")):
            return True
        # Apart from help/version, `-1` is the only boolean short flag in both monitor
        # CLIs, so an `f` after any run of `1`s is a clustered `-f` (`-1f`, `-1ftext`).
        is_short_flag = arg.startswith("-") and not arg.startswith("--")
        if is_short_flag and arg[1:].lstrip("1").startswith("f"):
            return True
    return False


def build_raw_monitor_args(forwarded_args: Sequence[str], *, json_mode: bool) -> list[str]:
    """Prepares passthrough arguments for `emu-dev-cli monitor raw`."""
    args = list(forwarded_args)
    if args[:1] == [_ARGS_SEPARATOR]:
        args = args[1:]
    if json_mode and not _has_format_flag(args):
        args = ["-f", "json", *args]
    return args


@contextlib.contextmanager
def _defer_sigint() -> Iterator[None]:
    """Defers main-thread SIGINT with a Python no-op so children handle Ctrl+C.

    Uses a Python callable rather than `signal.SIG_IGN` because POSIX children
    inherit `SIG_IGN` across `execve`, which would disable Ctrl+C inside the
    child monitor; Python handlers reset to `SIG_DFL` in the child on `execve`.
    Preserves a pre-existing `SIG_IGN` disposition (e.g. non-interactive `&`).
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    previous = signal.getsignal(signal.SIGINT)
    if previous is signal.SIG_IGN:
        yield
        return

    def _noop_sigint(_signum: int, _frame: Any) -> None:
        return None

    signal.signal(signal.SIGINT, _noop_sigint)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def run_monitor_process(
    process_runner: ProcessRunner,
    backend: ResolvedMonitorBackend,
    monitor_args: Sequence[str],
    *,
    timeout_sec: float | None,
    stream_output: bool,
) -> ProcessResult:
    """Runs the resolved monitor backend through `process_runner`."""
    cmd = [*backend.argv_prefix, *monitor_args]
    with _defer_sigint():
        return process_runner.run(
            cmd, env=backend.env, timeout_sec=timeout_sec, stream_output=stream_output
        )
