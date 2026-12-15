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
"""Injectable filesystem seam and non-link-following I/O primitives.

Every helper catches broad `Exception` subclasses intentionally so injected
filesystem hooks (and exotic host-OS / virtual-FS faults) honor `P1`'s no-raise
fault envelope by converting unexpected failures into structured `BundleProblem`
diagnostics rather than aborting CLI install/status calls.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import stat
from typing import Any, NamedTuple, Protocol

from install.plugin_bundle_core import (
    SiblingProbeResult,
    SkillsDirInspection,
)
from install.plugin_bundle_manifest import (
    SkillBundleManifest,
    SkillManifest,
    build_skill_bundle_manifest,
    parse_first_party_shared_manifest,
    parse_upstream_manifest,
)
from install.plugin_bundle_stamp import (
    FIRST_PARTY_SHARED_MANIFEST_RELPATH,
    PLUGIN_JSON_NAME,
    SIBLING_PSTACK_DIR_NAME,
    SKILLS_DIR_NAME,
    UPSTREAM_MANIFEST_RELPATH,
    BundleProblem,
    EntryKind,
    filter_plugin_manifest,
    parse_json_object_text,
)


class _ManifestParser(Protocol):
    """Callable protocol for single-file skill manifest parsers."""

    def __call__(
        self,
        raw_text: str | None,
        *,
        path: str = ...,
    ) -> SkillManifest:
        """Parses one manifest file's UTF-8 text into a `SkillManifest`."""


def _default_write_text(path: Path, text: str) -> None:
    """Writes UTF-8 text with explicit LF endings to avoid CRLF doubling."""
    Path(path).write_text(text, encoding="utf-8", newline="\n")


def _default_copy_file(src: Path, dst: Path) -> object:
    """Copies file bytes without `copystat`, which x20 rejects with EINVAL."""
    return shutil.copyfile(src, dst)


def _default_resolve(path: Path) -> Path:
    """Resolves `path` without requiring the target to exist."""
    return Path(path).resolve(strict=False)


def _default_mkdir(path: Path) -> None:
    """Creates `path` and any missing parent directories."""
    Path(path).mkdir(parents=True, exist_ok=True)


def _default_chmod(path: Path, mode: int) -> None:
    """Applies `mode` via `os.chmod` at call time rather than import time."""
    os.chmod(path, mode)


def _is_aliased_or_nested(path_a: Path, path_b: Path) -> bool:
    """Returns True if two resolved paths match or nest inside each other."""
    return (path_a == path_b or path_a.is_relative_to(path_b) or
            path_b.is_relative_to(path_a))


@dataclass(frozen=True)
class PluginBundleFs:
    """Injectable filesystem operations seam with stdlib defaults."""

    lstat: Callable[[Path], Any] = os.lstat
    readlink: Callable[[Path], str] = os.readlink
    read_bytes: Callable[[Path], bytes] = Path.read_bytes
    listdir: Callable[[Path], list[str]] = os.listdir
    unlink: Callable[[Path], None] = os.unlink
    rmtree: Callable[[Path], None] = shutil.rmtree
    rmdir: Callable[[Path], None] = os.rmdir
    write_text: Callable[[Path, str], None] = _default_write_text
    copy2: Callable[[Path, Path], object] = _default_copy_file
    resolve: Callable[[Path], Path] = _default_resolve
    mkdir: Callable[[Path], None] = _default_mkdir
    chmod: Callable[[Path, int], None] = _default_chmod


DEFAULT_FS: PluginBundleFs = PluginBundleFs()


class EntryClassification(NamedTuple):
    """Non-link-following filesystem classification of a single path."""

    kind: EntryKind
    problem: BundleProblem | None = None


class TextReadResult(NamedTuple):
    """Outcome of `read_text_no_follow` (`None` fields when missing/failed)."""

    text: str | None
    raw_bytes: bytes | None
    problem: BundleProblem | None


class FilteredPluginJsonResult(NamedTuple):
    """Outcome of reading, validating, and filtering `plugin.json`."""

    filtered: dict[str, Any] | None
    base_version: str | None
    error: str | None
    problems: tuple[BundleProblem, ...]


class LoadedManifestsResult(NamedTuple):
    """Combined parsed skill manifests plus raw bytes for stamp hashing."""

    manifest: SkillBundleManifest
    upstream_raw: bytes | None
    first_party_raw: bytes | None


def classify_entry(
    path: Path,
    fs: PluginBundleFs = DEFAULT_FS,
) -> EntryClassification:
    """Classifies `path` via `lstat` without following symlinks or links."""
    try:
        st = fs.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return EntryClassification("missing", None)
    except Exception as exc:
        return EntryClassification(
            "error",
            BundleProblem("lstat_failed", str(path), str(exc)),
        )

    if stat.S_ISLNK(st.st_mode):
        return EntryClassification("symlink", None)
    file_attrs = getattr(st, "st_file_attributes", 0) or 0
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if (file_attrs & reparse_flag) or getattr(st, "st_reparse_tag", 0):
        return EntryClassification("reparse_point", None)
    if stat.S_ISDIR(st.st_mode):
        return EntryClassification("dir", None)
    if stat.S_ISREG(st.st_mode):
        return EntryClassification("file", None)
    return EntryClassification("other", None)


def probe_sibling_pstack(
    dest_dir: Path,
    fs: PluginBundleFs = DEFAULT_FS,
) -> SiblingProbeResult:
    """Probes only the sibling `pstack` entry adjacent to `dest_dir`."""
    dest_path = Path(dest_dir)
    if dest_path.parent == dest_path:
        return SiblingProbeResult(kind="absent")

    sibling = dest_path.parent / SIBLING_PSTACK_DIR_NAME
    entry = classify_entry(sibling, fs)
    if entry.kind == "missing":
        return SiblingProbeResult(kind="absent")
    if entry.problem is not None:
        return SiblingProbeResult(kind="probe_error", problems=(entry.problem,))
    if entry.kind in ("symlink", "reparse_point"):
        try:
            return SiblingProbeResult(kind=entry.kind,
                                      target=fs.readlink(sibling))
        except Exception as exc:
            prob = BundleProblem("probe_readlink_failed", str(sibling),
                                 str(exc))
            return SiblingProbeResult(kind=entry.kind,
                                      target=None,
                                      problems=(prob,))
    if entry.kind == "dir":
        pj_entry = classify_entry(sibling / PLUGIN_JSON_NAME, fs)
        if pj_entry.kind == "missing":
            return SiblingProbeResult(kind="dir_without_plugin_json")
        if pj_entry.problem is not None:
            return SiblingProbeResult(kind="probe_error",
                                      problems=(pj_entry.problem,))
        return SiblingProbeResult(kind="plugin_dir")
    if entry.kind == "file":
        return SiblingProbeResult(kind="file")
    return SiblingProbeResult(kind="other")


def read_text_no_follow(
    path: Path,
    fs: PluginBundleFs = DEFAULT_FS,
) -> TextReadResult:
    """Reads UTF-8 text and raw bytes from a regular file without links."""
    entry = classify_entry(path, fs)
    if entry.kind == "missing":
        return TextReadResult(None, None, None)
    if entry.kind != "file":
        problem = entry.problem or BundleProblem("not_regular_file", str(path),
                                                 f"Found {entry.kind}")
        return TextReadResult(None, None, problem)
    try:
        raw = fs.read_bytes(path)
        return TextReadResult(raw.decode("utf-8"), raw, None)
    except UnicodeDecodeError as exc:
        return TextReadResult(
            None, None, BundleProblem("invalid_utf8", str(path), str(exc)))
    except Exception as exc:
        return TextReadResult(None, None,
                              BundleProblem("read_failed", str(path), str(exc)))


def read_json_object_no_follow(
    path: Path,
    fs: PluginBundleFs = DEFAULT_FS,
) -> dict[str, Any] | BundleProblem:
    """Reads and parses a regular JSON object file without following links."""
    res = read_text_no_follow(path, fs)
    if res.problem is not None:
        return res.problem
    if res.text is None:
        return BundleProblem("missing_file", str(path), f"Missing {path}")
    return parse_json_object_text(res.text, str(path))


def load_filtered_source_plugin_json(
    source_dir: Path,
    fs: PluginBundleFs = DEFAULT_FS,
) -> FilteredPluginJsonResult:
    """Reads, validates, and filters `<source_dir>/plugin.json`."""
    plugin_json_path = Path(source_dir) / PLUGIN_JSON_NAME
    raw_plugin = read_json_object_no_follow(plugin_json_path, fs=fs)
    if isinstance(raw_plugin, BundleProblem):
        err_msg = (f"Invalid plugin.json ({raw_plugin.path}): "
                   f"{raw_plugin.detail}")
        return FilteredPluginJsonResult(
            filtered=None,
            base_version=None,
            error=err_msg,
            problems=(raw_plugin,),
        )
    filtered_res = filter_plugin_manifest(
        raw_plugin,
        path=str(plugin_json_path),
    )
    if filtered_res.filtered is None:
        detail = (filtered_res.problems[0].detail
                  if filtered_res.problems else "invalid version")
        return FilteredPluginJsonResult(
            filtered=None,
            base_version=None,
            error=f"Invalid plugin.json ({plugin_json_path}): {detail}",
            problems=filtered_res.problems,
        )
    return FilteredPluginJsonResult(
        filtered=filtered_res.filtered,
        base_version=filtered_res.base_version,
        error=None,
        problems=filtered_res.problems,
    )


def check_source_dest_aliasing(
    source_dir: Path,
    dest_dir: Path,
    fs: PluginBundleFs = DEFAULT_FS,
) -> BundleProblem | None:
    """Checks whether `dest_dir` or `<dest_dir>/skills` aliases `source_dir`.

    Args:
        source_dir: Bundled plugin source directory.
        dest_dir: Installed plugin destination directory.
        fs: Injectable filesystem seam.

    Returns:
        `None` when `source_dir` and `dest_dir` are disjoint, or a
        `BundleProblem` describing the aliasing, nesting, or resolution error.
    """
    try:
        source_real = fs.resolve(Path(source_dir))
        dest_real = fs.resolve(Path(dest_dir))
        if _is_aliased_or_nested(source_real, dest_real):
            return BundleProblem(
                "source_dest_aliased",
                str(dest_dir),
                f"{dest_real} aliases/nests with {source_real}",
            )
        skills_path = Path(dest_dir) / SKILLS_DIR_NAME
        if classify_entry(skills_path, fs).kind != "missing":
            skills_real = fs.resolve(skills_path)
            if _is_aliased_or_nested(source_real, skills_real):
                return BundleProblem(
                    "skills_dest_aliased",
                    str(skills_path),
                    f"{skills_real} aliases/nests with {source_real}",
                )
    except Exception as exc:
        return BundleProblem("aliasing_check_failed", str(dest_dir), str(exc))
    return None


def inspect_skills_dir(
    base_dir: Path,
    fs: PluginBundleFs = DEFAULT_FS,
) -> SkillsDirInspection:
    """Inspects `<base_dir>/skills` and direct children without links."""
    skills_dir = Path(base_dir) / SKILLS_DIR_NAME
    root_entry = classify_entry(skills_dir, fs)
    if root_entry.kind == "missing":
        return SkillsDirInspection("missing", {}, ())
    if root_entry.kind != "dir":
        problem = root_entry.problem or BundleProblem(
            "skills_root_not_dir",
            str(skills_dir),
            f"Found {root_entry.kind}",
        )
        return SkillsDirInspection(root_entry.kind, {}, (problem,))
    try:
        names = sorted(fs.listdir(skills_dir))
    except Exception as exc:
        return SkillsDirInspection(
            "error",
            {},
            (BundleProblem("skills_listdir_failed", str(skills_dir),
                           str(exc)),),
        )

    entries: dict[str, EntryKind] = {}
    problems: list[BundleProblem] = []
    for name in names:
        child = classify_entry(skills_dir / name, fs)
        entries[name] = child.kind
        if child.problem is not None:
            problems.append(child.problem)
    return SkillsDirInspection("dir", entries, tuple(problems))


def _load_single_manifest(
    source_path: Path,
    rel_path: str,
    parser: _ManifestParser,
    fs: PluginBundleFs,
) -> tuple[SkillManifest, bytes | None]:
    """Loads one skill manifest without following intermediate or leaf links."""
    parts = rel_path.split("/")
    current = source_path
    for parent_part in parts[:-1]:
        current = current / parent_part
        parent_entry = classify_entry(current, fs)
        if parent_entry.kind == "missing":
            full_target = source_path.joinpath(*parts)
            return parser(None, path=str(full_target)), None
        if parent_entry.kind != "dir":
            err = parent_entry.problem or BundleProblem(
                "not_regular_dir",
                str(current),
                f"Found {parent_entry.kind}",
            )
            return (
                SkillManifest(problems=(err,), present=True, fatal_problem=err),
                None,
            )
    target = current / parts[-1]
    read_res = read_text_no_follow(target, fs)
    if read_res.problem is not None:
        return (
            SkillManifest(
                problems=(read_res.problem,),
                present=True,
                fatal_problem=read_res.problem,
            ),
            None,
        )
    return parser(read_res.text, path=str(target)), read_res.raw_bytes


def load_skill_bundle_manifests(
    source_dir: Path,
    fs: PluginBundleFs = DEFAULT_FS,
) -> LoadedManifestsResult:
    """Loads both skill manifests without following intermediate links."""
    source_path = Path(source_dir)
    upstream, upstream_raw = _load_single_manifest(
        source_path,
        UPSTREAM_MANIFEST_RELPATH,
        parse_upstream_manifest,
        fs,
    )
    first_party, first_party_raw = _load_single_manifest(
        source_path,
        FIRST_PARTY_SHARED_MANIFEST_RELPATH,
        parse_first_party_shared_manifest,
        fs,
    )
    return LoadedManifestsResult(
        manifest=build_skill_bundle_manifest(upstream, first_party),
        upstream_raw=upstream_raw,
        first_party_raw=first_party_raw,
    )


def validate_dest_skills_write_target(
    dest_dir: Path,
    rel_dir: Path,
    dst_file: Path | None = None,
    fs: PluginBundleFs = DEFAULT_FS,
) -> BundleProblem | None:
    """Validates directory prefixes under `<dest>/skills` and optional leaf.

    Args:
        dest_dir: Installed plugin destination directory.
        rel_dir: Destination-relative directory path under `skills/`.
        dst_file: Full destination file path to validate, or `None` to check
            directory prefixes only.
        fs: Injectable filesystem seam.

    Returns:
        `None` when every directory prefix is missing or a regular directory
        and `dst_file` (when given) is missing or a regular file; otherwise a
        `BundleProblem` describing the blocked target.
    """
    current = Path(dest_dir)
    for part in rel_dir.parts:
        current = current / part
        entry = classify_entry(current, fs)
        if entry.kind not in ("missing", "dir"):
            return entry.problem or BundleProblem(
                "copy_target_not_dir",
                str(current),
                f"Found {entry.kind}",
            )
    if dst_file is None:
        return None
    dst_entry = classify_entry(dst_file, fs)
    if dst_entry.kind not in ("missing", "file"):
        return dst_entry.problem or BundleProblem(
            "copy_target_not_file",
            str(dst_file),
            f"Found {dst_entry.kind}",
        )
    return None
