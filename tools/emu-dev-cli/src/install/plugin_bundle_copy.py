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
"""Destination mutation, pruning, invalidation, rendering, and copy helpers.

All filesystem mutations flow through `PluginBundleFs`, and broad
`except Exception` blocks convert unexpected I/O faults into `BundleProblem`
diagnostics or `CopyTreeResult.error` to preserve `P1`'s no-raise envelope.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import os
from pathlib import Path
import shlex
from typing import Any, NamedTuple

from install.plugin_bundle_core import (
    PruneResult,
    PstackReconciliationPlan,
)
from install.plugin_bundle_fs import (
    DEFAULT_FS,
    PluginBundleFs,
    classify_entry,
    read_text_no_follow,
    validate_dest_skills_write_target,
)
from install.plugin_bundle_stamp import (
    FIRST_PARTY_SHARED_MANIFEST_RELPATH,
    PLUGIN_JSON_NAME,
    SKILLS_DIR_NAME,
    BundleProblem,
    EntryKind,
    PluginBundleSpec,
    PluginInstallStamp,
    extract_base_version,
    format_invalidated_version,
    is_valid_skill_dir_name,
    parse_json_object_text,
)


class CopyTreeResult(NamedTuple):
    """Outcome of copying a plugin source tree under containment rules."""

    installed_files: tuple[str, ...] = ()
    problems: tuple[BundleProblem, ...] = ()
    skipped_any: bool = False
    error: Exception | None = None


def prune_dest_skills(
    dest_dir: Path,
    paths_to_prune: Sequence[str],
    *,
    skills_root_kind: EntryKind | None = None,
    fs: PluginBundleFs = DEFAULT_FS,
) -> PruneResult:
    """Prunes targeted direct children under `<dest_dir>/skills` safely.

    Args:
        dest_dir: Installed plugin destination directory.
        paths_to_prune: Direct child paths under `<dest_dir>/skills` to prune.
        skills_root_kind: Pre-inspected kind of `<dest_dir>/skills`, or `None`
            to inspect on demand before pruning.
        fs: Injectable filesystem seam.

    Returns:
        `PruneResult` with removed paths and any non-fatal prune problems.
    """
    if not paths_to_prune or (skills_root_kind is not None and
                              skills_root_kind != "dir"):
        return PruneResult()

    skills_dir = Path(dest_dir) / SKILLS_DIR_NAME
    if classify_entry(skills_dir, fs).kind != "dir":
        return PruneResult()

    pruned: list[str] = []
    problems: list[BundleProblem] = []
    for raw_path in paths_to_prune:
        child = Path(raw_path)
        if child.parent != skills_dir or not is_valid_skill_dir_name(
                child.name):
            problems.append(
                BundleProblem(
                    "prune_outside_skills_dir",
                    raw_path,
                    "Not a direct skill child",
                ))
            continue
        entry = classify_entry(child, fs)
        if entry.kind in ("missing", "error"):
            if entry.problem is not None:
                problems.append(entry.problem)
            continue
        try:
            if entry.kind == "symlink":
                fs.unlink(child)
                pruned.append(raw_path)
            elif entry.kind == "dir":
                fs.rmtree(child)
                pruned.append(raw_path)
            else:
                problems.append(
                    BundleProblem(
                        "prune_non_dir_entry",
                        raw_path,
                        f"Left {entry.kind} in place",
                    ))
        except Exception as exc:
            problems.append(BundleProblem("prune_failed", raw_path, str(exc)))

    try:
        if not fs.listdir(skills_dir):
            fs.rmdir(skills_dir)
    except Exception as exc:
        problems.append(
            BundleProblem("prune_rmdir_failed", str(skills_dir), str(exc)))
    return PruneResult(pruned=tuple(pruned), problems=tuple(problems))


def invalidate_installed_stamp(
    dest_dir: Path,
    fallback_base_version: str,
    fs: PluginBundleFs = DEFAULT_FS,
) -> BundleProblem | None:
    """Rewrites installed `plugin.json` `version` to an invalidation sentinel.

    Args:
        dest_dir: Installed plugin destination directory.
        fallback_base_version: Base version used when the existing version is
            missing or invalid.
        fs: Injectable filesystem seam.

    Returns:
        `None` when `plugin.json` is absent or successfully invalidated;
        otherwise a `BundleProblem` describing why invalidation was refused.
    """
    plugin_json_path = Path(dest_dir) / PLUGIN_JSON_NAME
    res = read_text_no_follow(plugin_json_path, fs)
    if res.problem is not None and res.problem.code != "invalid_utf8":
        return res.problem
    if res.text is None and res.problem is None:
        return None

    parsed = (parse_json_object_text(res.text, str(plugin_json_path))
              if res.text is not None else None)
    payload: dict[str, Any] = dict(parsed) if isinstance(parsed, dict) else {}
    existing_version = payload.get("version")
    extracted_base = (extract_base_version(existing_version)
                      if existing_version is not None else None)
    payload["version"] = format_invalidated_version(extracted_base or
                                                    fallback_base_version)
    try:
        fs.write_text(
            plugin_json_path,
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        )
    except Exception as exc:
        return BundleProblem(
            "stamp_invalidation_failed",
            str(plugin_json_path),
            str(exc),
        )
    return None


def _mark_script_executable(
    dst_file: Path,
    spec: PluginBundleSpec,
    fs: PluginBundleFs,
) -> None:
    """Marks `dst_file` executable, falling back to owner-only on x20."""
    modes = (
        (spec.executable_mode,)
        if spec.owner_only_executable_mode == spec.executable_mode
        else (spec.executable_mode, spec.owner_only_executable_mode)
    )
    for mode in modes:
        try:
            fs.chmod(dst_file, mode)
            return
        except OSError:
            # x20 rejects group/other bits (EINVAL); Windows and non-POSIX
            # filesystems may reject POSIX execute bits altogether.
            continue


def render_plugin_file(
    src_file: Path,
    dst_file: Path,
    rel_posix: str,
    *,
    resolved_cli: str,
    cli_root: Path,
    spec: PluginBundleSpec,
    fs: PluginBundleFs,
) -> None:
    """Renders or copies one non-root-manifest plugin file by relative path."""

    def _read_lf(path: Path) -> str:
        return fs.read_bytes(path).decode("utf-8").replace("\r\n", "\n")

    if rel_posix == "hooks.json":
        escaped = json.dumps(resolved_cli, ensure_ascii=False)[1:-1]
        rendered = _read_lf(src_file).replace("__EMU_DEV_CLI_BIN__", escaped)
        fs.write_text(dst_file, rendered)
    elif rel_posix == "mcp_config.json":
        use_posix = "\\" not in resolved_cli and os.name != "nt"
        parts = [
            token.strip("\"'")
            for token in shlex.split(resolved_cli, posix=use_posix)
        ] or ["emu-dev-cli"]
        mcp_payload = {
            "mcpServers": {
                "aemu-harness-mcp": {
                    "command": parts[0],
                    "args": parts[1:] + ["harness", "mcp-server"],
                }
            }
        }
        fs.write_text(
            dst_file,
            json.dumps(mcp_payload, indent=2, ensure_ascii=False) + "\n",
        )
    elif rel_posix == spec.sidecar_libs_catalog_relpath:
        fs.write_text(
            dst_file,
            json.dumps(spec.reusable_libs_catalog, indent=2, ensure_ascii=False)
            + "\n",
        )
    elif src_file.suffix == ".py":
        escaped_root = json.dumps(str(cli_root), ensure_ascii=False)[1:-1]
        rendered = _read_lf(src_file).replace(
            "__EMU_DEV_CLI_SRC_DIR__",
            escaped_root,
        )
        fs.write_text(dst_file, rendered)
    else:
        fs.copy2(src_file, dst_file)
    if dst_file.suffix == ".py":
        _mark_script_executable(dst_file, spec, fs)


def copy_plugin_tree(
    src_dir: Path,
    dest_dir: Path,
    plan: PstackReconciliationPlan,
    render_file: Callable[[Path, Path, str], None],
    fs: PluginBundleFs = DEFAULT_FS,
) -> CopyTreeResult:
    """Walks `src_dir` via `fs`, enforcing `<dest>/skills/` containment.

    Returns:
        `CopyTreeResult` carrying written file paths, recorded problems,
        whether any target or non-regular source entry was skipped, and any
        fatal exception raised mid-walk.
    """
    allowed_copy_dirs = set(plan.skills_to_copy)
    installed_files: list[str] = []
    problems: list[BundleProblem] = []
    skipped_any = False

    def _walk(cur_src: Path, rel_root: Path) -> None:
        nonlocal skipped_any
        in_skills_root = rel_root.parts == (SKILLS_DIR_NAME,)
        if in_skills_root and plan.skills_root_blocked:
            if (plan.manifest.first_party.present or
                    any(name in plan.allowed_skill_dirs
                        for name in plan.skills_to_skip)):
                skipped_any = True
            return

        target_root = dest_dir / rel_root
        under_skills = bool(rel_root.parts and
                            rel_root.parts[0] == SKILLS_DIR_NAME)
        if under_skills and not in_skills_root:
            dir_err = validate_dest_skills_write_target(
                dest_dir,
                rel_root,
                fs=fs,
            )
            if dir_err is not None:
                problems.append(dir_err)
                skipped_any = True
                return
            fs.mkdir(target_root)

        subdirs: list[str] = []
        files: list[str] = []
        for name in sorted(fs.listdir(cur_src)):
            entry = classify_entry(cur_src / name, fs)
            if entry.problem is not None:
                raise OSError(entry.problem.detail)
            if entry.kind == "dir":
                if not in_skills_root or name in allowed_copy_dirs:
                    subdirs.append(name)
            elif entry.kind == "file":
                files.append(name)
            elif not in_skills_root:
                problems.append(
                    BundleProblem(
                        "source_entry_not_regular",
                        str(cur_src / name),
                        f"Found {entry.kind}",
                    ))
                skipped_any = True

        for filename in files:
            rel_posix = (rel_root / filename).as_posix()
            if rel_posix == PLUGIN_JSON_NAME:
                continue
            if (in_skills_root and
                    rel_posix != FIRST_PARTY_SHARED_MANIFEST_RELPATH):
                continue
            dst_file = target_root / filename
            if under_skills:
                target_err = validate_dest_skills_write_target(
                    dest_dir,
                    rel_root,
                    dst_file,
                    fs=fs,
                )
                if target_err is not None:
                    problems.append(target_err)
                    skipped_any = True
                    continue
            fs.mkdir(target_root)
            render_file(cur_src / filename, dst_file, rel_posix)
            installed_files.append(str(dst_file))
        for dirname in subdirs:
            _walk(cur_src / dirname, rel_root / dirname)

    try:
        fs.mkdir(dest_dir)
        _walk(Path(src_dir), Path("."))
    except Exception as exc:
        return CopyTreeResult(
            installed_files=tuple(installed_files),
            problems=tuple(problems),
            skipped_any=skipped_any,
            error=exc,
        )
    return CopyTreeResult(
        installed_files=tuple(installed_files),
        problems=tuple(problems),
        skipped_any=skipped_any,
    )


def install_sidecar_web_security(
    cli_root: Path,
    dest_dir: Path,
    spec: PluginBundleSpec,
    fallback_src: Path,
    fs: PluginBundleFs,
) -> str:
    """Copies the CLI's `core/web/security.py` into the standalone sidecar."""
    web_sec_src = cli_root / "core" / "web" / "security.py"
    web_security_copy = dest_dir / spec.sidecar_web_security_relpath
    fs.mkdir(web_security_copy.parent)
    src_sec = (web_sec_src if classify_entry(web_sec_src, fs).kind
               in ("file", "symlink") else fallback_src)
    fs.copy2(src_sec, web_security_copy)
    return str(web_security_copy)


def write_final_plugin_manifest(
    dest_dir: Path,
    filtered_plugin: Mapping[str, Any],
    expected_stamp: PluginInstallStamp,
    skipped_copy: bool,
    fs: PluginBundleFs,
) -> str:
    """Writes root `plugin.json` with current or invalidated version stamp."""
    final_pj_path = dest_dir / PLUGIN_JSON_NAME
    final_version = (format_invalidated_version(str(filtered_plugin["version"]))
                     if skipped_copy else expected_stamp.format())
    final_plugin = {
        **filtered_plugin,
        "version": final_version,
    }
    fs.write_text(
        final_pj_path,
        json.dumps(final_plugin, indent=2, ensure_ascii=False) + "\n",
    )
    return str(final_pj_path)
