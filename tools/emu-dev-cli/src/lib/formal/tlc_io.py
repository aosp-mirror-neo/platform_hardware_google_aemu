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
"""Disk loading, `.dot` staging, and argument-validation helpers for TLC."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
import math
import os
from pathlib import Path
import shutil
from typing import Final

from core.errors import FormalGateError
from lib.formal.tlc_ast import STDLIB_TLA_MODULES, TlaModule, parse_tla_module
from lib.formal.tlc_cfg import TlcCfgSpec
from lib.formal.tlc_cfg_policy import assert_cfg_obligation_superset
from lib.formal.tlc_module_graph import (
    collect_all_operators,
    collect_transitive_assumes,
    collect_transitive_constants,
    collect_transitive_variables,
    resolve_spec_init_next,
)
from lib.formal.tlc_types import LoadedTlaSpec

_FORBIDDEN_EXTRA_FLAGS: Final[frozenset[str]] = frozenset({
    "-config",
    "-continue",
    "-coverage",
    "-depth",
    "-generate",
    "-metadir",
    "-simulate",
    "-workers",
})


def read_required_text(path: Path, label: str) -> str:
    """Reads a required UTF-8 file, wrapping OS/encoding failures."""
    if not path.is_file():
        raise FormalGateError(
            f"Missing {label} file: {path}",
            remediation=f"Provide an existing {label} path.",
            details={
                "path": str(path),
                "label": label
            },
        )
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise FormalGateError(
            f"Failed to read {label} file {path}: {exc}",
            remediation=f"Ensure {path} is readable UTF-8 text.",
            details={
                "path": str(path),
                "label": label
            },
            cause=exc,
        ) from exc


def load_local_module_graph(
    root_tla: Path,
    search_dirs: Sequence[Path],
) -> tuple[str, str, dict[str, TlaModule], dict[str, Path]]:
    """Loads `root_tla` and transitive local `EXTENDS`/`INSTANCE` modules."""
    root_src = read_required_text(root_tla, "TLA+ spec")
    root_mod = parse_tla_module(root_src, source_name=root_tla.name)
    modules: dict[str, TlaModule] = {root_mod.name: root_mod}
    paths: dict[str, Path] = {root_mod.name: root_tla}
    dirs = (root_tla.parent, *search_dirs)
    seen_ext: set[str] = {root_mod.name}
    pending: deque[str] = deque((*root_mod.extends, *root_mod.instances))
    while pending:
        ext = pending.popleft()
        if ext in seen_ext or ext in STDLIB_TLA_MODULES:
            continue
        seen_ext.add(ext)
        cand = next(
            (d / f"{ext}.tla" for d in dirs if (d / f"{ext}.tla").is_file()),
            None)
        if cand is None:
            # Tolerate TLC bundled/community modules resolved inside the JAR.
            continue
        src = read_required_text(cand, f"TLA+ module {ext}")
        mod = parse_tla_module(src, source_name=cand.name)
        if mod.name != ext:
            raise FormalGateError(
                f"Module header mismatch in {cand}: expected MODULE {ext}, "
                f"found MODULE {mod.name}.",
                remediation=f"Rename header inside {cand.name} to `{ext}`.",
                details={
                    "path": str(cand),
                    "expected": ext,
                    "actual": mod.name,
                },
            )
        modules[mod.name] = mod
        paths[mod.name] = cand
        pending.extend(mod.extends)
        pending.extend(mod.instances)
    return root_mod.name, root_src, modules, paths


def build_loaded_spec(
    root_name: str,
    raw_src: str,
    cfg: TlcCfgSpec,
    modules: Mapping[str, TlaModule],
) -> LoadedTlaSpec:
    """Constructs a frozen `LoadedTlaSpec` once per parsed `.tla`/`.cfg`."""
    ops = collect_all_operators(root_name, modules)
    variables = collect_transitive_variables(root_name, modules)
    consts = collect_transitive_constants(root_name, modules)
    assumes = collect_transitive_assumes(root_name, modules)
    init_op, next_op = resolve_spec_init_next(cfg, ops, source_name=root_name)
    return LoadedTlaSpec(
        root_module=root_name,
        raw_source=raw_src,
        cfg=cfg,
        modules=modules,
        operators=ops,
        variables=variables,
        constants=consts,
        assumes=assumes,
        init_op=init_op,
        next_op=next_op,
    )


def format_workers(workers: int | str) -> str:
    """Validates and normalizes the `-workers` argument for TLC."""
    if isinstance(workers, str):
        val = workers.strip().lower()
        if val == "auto" or (val.isdigit() and int(val) >= 1):
            return val
        raise FormalGateError(
            f"Invalid TLC workers {workers!r}; expected >= 1 or 'auto'.",
            remediation="Pass a positive integer or 'auto'.",
            details={"workers": workers},
        )
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise FormalGateError(
            f"Invalid TLC workers count {workers!r}; expected >= 1.",
            remediation="Pass a positive integer or 'auto'.",
            details={"workers": workers},
        )
    return str(workers)


def validate_timeout_sec(value: float) -> float:
    """Rejects `bool`, `NaN`, `inf`, and non-positive timeout values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FormalGateError(
            f"timeout_sec must be a finite positive number, got {value!r}.",
            remediation="Pass a positive float timeout in seconds.",
            details={"timeout_sec": value},
        )
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0:
        raise FormalGateError(
            f"timeout_sec must be finite and > 0, got {value!r}.",
            remediation="Pass a positive finite timeout in seconds.",
            details={"timeout_sec": value},
        )
    return fval


def validate_extra_tlc_args(extra_args: Sequence[str],
                            allow_deadlock: bool) -> tuple[str, ...]:
    """Blocks unrequested `-deadlock` and managed TLC CLI flag overrides."""
    out: list[str] = []
    for raw in extra_args:
        arg = str(raw)
        flag = arg.split("=", 1)[0].strip()
        if flag == "-deadlock" and not allow_deadlock:
            raise FormalGateError(
                "Passing '-deadlock' to TLC is forbidden unless "
                "allow_deadlock=True is explicitly requested.",
                remediation="Remove '-deadlock' or pass allow_deadlock=True.",
                details={"flag": arg},
            )
        if flag in _FORBIDDEN_EXTRA_FLAGS:
            raise FormalGateError(
                f"Overriding managed TLC flag {flag!r} via extra_tlc_args is "
                "forbidden.",
                remediation=f"Use the dedicated TlcRunner parameter instead "
                f"of passing {flag!r} in extra_tlc_args.",
                details={"flag": flag},
            )
        out.append(arg)
    return tuple(out)


def publish_staged_dot(staged: Path, dest: Path) -> str | None:
    """Atomically moves a verified TLC `.dot` dump to `dest`."""
    src = staged if staged.is_file() else Path(f"{staged}.dot")
    if not src.is_file():
        return None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))
    except OSError as exc:
        raise FormalGateError(
            f"Failed to publish `.dot` artifact to {dest}: {exc}",
            remediation="Check destination directory permissions.",
            details={"dest": str(dest)},
            cause=exc,
        ) from exc
    return str(dest)


def validate_max_heap_mb(value: int) -> int:
    """Rejects `bool`, non-int, and non-positive JVM heap limits."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise FormalGateError(
            f"max_heap_mb must be a positive int, got {value!r}.",
            remediation="Pass a positive integer megabyte heap limit.",
            details={"max_heap_mb": value},
        )
    return value


def validate_coverage_interval(value: int) -> int:
    """Rejects `bool`, non-int, and negative `-coverage` intervals."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise FormalGateError(
            f"coverage_interval_min must be a non-negative int, got {value!r}.",
            remediation="Pass an integer >= 0.",
            details={"coverage_interval_min": value},
        )
    return value


def build_tlc_command(
    *,
    java_bin: str,
    jar_path: str,
    max_heap_mb: int,
    jvm_flags: Sequence[str],
    tla_file: Path,
    cfg_file: Path,
    metadir: Path,
    search_dirs: Sequence[Path],
    workers: str,
    cov_min: int,
    allow_deadlock: bool,
    staged_dot_path: Path | None,
    extra_args: Sequence[str],
) -> list[str]:
    """Constructs the `java ... tlc2.TLC` argv list."""
    cmd = [java_bin]
    if search_dirs:
        libs = os.pathsep.join(str(d) for d in search_dirs)
        cmd.append(f"-DTLA-Library={libs}")
    cmd.extend([
        f"-Xmx{max_heap_mb}m",
        *jvm_flags,
        "-cp",
        jar_path,
        "tlc2.TLC",
        "-workers",
        workers,
        "-metadir",
        str(metadir),
        "-coverage",
        str(cov_min),
        "-config",
        str(cfg_file),
    ])
    if allow_deadlock and "-deadlock" not in extra_args:
        cmd.append("-deadlock")
    if staged_dot_path is not None:
        cmd.extend(["-dump", "dot,actionlabels", str(staged_dot_path)])
    cmd.extend(extra_args)
    cmd.append(str(tla_file))
    return cmd


def stage_companion_files(
    root: Path,
    *,
    module_name: str,
    tla_text: str,
    cfg_text: str,
    mod_paths: Mapping[str, Path],
    root_name: str,
) -> tuple[Path, Path]:
    """Writes staged companion `.tla`/`.cfg` and local `EXTENDS`/`INSTANCE`s."""
    try:
        for name, src_p in mod_paths.items():
            if name != root_name:
                shutil.copyfile(src_p, root / f"{name}.tla")
        comp_tla = root / f"{module_name}.tla"
        comp_cfg = root / f"{module_name}_companion.cfg"
        comp_tla.write_text(tla_text, encoding="utf-8")
        comp_cfg.write_text(cfg_text, encoding="utf-8")
    except OSError as exc:
        raise FormalGateError(
            f"Failed to stage Phase-2 companion files: {exc}",
            remediation="Check temp directory write permissions.",
            details={"dir": str(root)},
            cause=exc,
        ) from exc
    return comp_tla, comp_cfg


def validate_single_run_args(
    *,
    expect_violation: str | None,
    expect_deadlock: bool,
    allow_deadlock: bool,
    coverage_interval_min: int,
    extra_tlc_args: Sequence[str],
) -> tuple[int, tuple[str, ...]]:
    """Validates `run_single` pre-invocation invariants."""
    cov_min = validate_coverage_interval(coverage_interval_min)
    if expect_violation is not None and not expect_violation.strip():
        raise FormalGateError(
            "expect_violation must be a non-empty identifier.",
            remediation="Pass a concrete invariant/property/assert name.",
            details={"expect_violation": expect_violation},
        )
    if expect_deadlock and allow_deadlock:
        raise FormalGateError(
            "Cannot combine expect_deadlock=True with allow_deadlock=True.",
            remediation="Disable either expect_deadlock or allow_deadlock.",
        )
    return cov_min, validate_extra_tlc_args(extra_tlc_args, allow_deadlock)


def validate_differential_args(
    *,
    target: str | None,
    expect_deadlock: bool,
    allow_deadlock: bool,
) -> None:
    """Validates `run_differential` target & deadlock flags before disk I/O."""
    if expect_deadlock and allow_deadlock:
        raise FormalGateError(
            "Cannot combine expect_deadlock=True with allow_deadlock=True.",
            remediation="Disable either expect_deadlock or allow_deadlock.",
        )
    if not expect_deadlock and (target is None or not target.strip()):
        raise FormalGateError(
            "run_differential requires a non-empty `target` or "
            "`expect_deadlock=True`.",
            remediation="Pass target='<Obligation>' or expect_deadlock=True.",
            details={"target": target},
        )


def resolve_paths(paths: Sequence[str | os.PathLike[str]]) -> tuple[Path, ...]:
    """Resolves a sequence of path-likes to absolute `Path` objects."""
    return tuple(Path(os.fspath(d)).resolve() for d in paths)


def load_differential_specs(
    *,
    buggy_tla: Path,
    buggy_cfg: Path,
    fixed_tla: Path,
    fixed_cfg: Path,
    search_dirs: Sequence[Path],
    target: str | None,
    allow_deadlock: bool,
    require_target_in_cfg: bool,
) -> tuple[
        LoadedTlaSpec,
        LoadedTlaSpec,
        Mapping[str, Path],
]:
    """Reads, validates `.cfg` superset, and parses Buggy & Fixed once each."""
    b_cfg, f_cfg = assert_cfg_obligation_superset(
        read_required_text(buggy_cfg, "Buggy .cfg"),
        read_required_text(fixed_cfg, "Fixed .cfg"),
        target=target,
        allow_deadlock=allow_deadlock,
        buggy_name=buggy_cfg.name,
        fixed_name=fixed_cfg.name,
        require_target_in_cfg=require_target_in_cfg,
    )
    b_root, b_src, b_mods, _ = load_local_module_graph(buggy_tla, search_dirs)
    f_root, f_src, f_mods, f_paths = load_local_module_graph(
        fixed_tla, search_dirs)
    return (
        build_loaded_spec(b_root, b_src, b_cfg, b_mods),
        build_loaded_spec(f_root, f_src, f_cfg, f_mods),
        f_paths,
    )
