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
"""Source preparation, reconciliation planning, and status read helpers.

All filesystem reads flow through `PluginBundleFs` so virtual filesystems and
injected I/O faults remain 100% substitutable.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import fnmatch
import json
import os
from pathlib import Path
from typing import Any, NamedTuple

from install.plugin_bundle_core import (
    PstackReconciliationPlan,
    SiblingProbeResult,
    SkillsDirInspection,
    build_pstack_reconciliation_plan,
    decide_pstack_skills_mode,
)
from install.plugin_bundle_fs import (
    DEFAULT_FS,
    LoadedManifestsResult,
    PluginBundleFs,
    check_source_dest_aliasing,
    classify_entry,
    inspect_skills_dir,
    load_filtered_source_plugin_json,
    load_skill_bundle_manifests,
    probe_sibling_pstack,
    read_json_object_no_follow,
)
from install.plugin_bundle_manifest import (
    SkillBundleManifest,
    build_skill_bundle_manifest,
)
from install.plugin_bundle_stamp import (
    FIRST_PARTY_SHARED_MANIFEST_RELPATH,
    PLUGIN_JSON_NAME,
    SIBLING_PSTACK_DIR_NAME,
    SKILLS_DIR_NAME,
    UPSTREAM_MANIFEST_RELPATH,
    WATCHED_CLI_SRC_RELPATHS,
    WATCHED_CLI_UI_ASSET_GLOBS,
    BundleProblem,
    EffectiveMode,
    ParsedPluginStamp,
    PluginBundleSpec,
    PluginInstallStamp,
    compute_plugin_install_stamp,
    normalize_skill_dir_slug,
    parse_plugin_install_stamp,
)


class SourceBundleResult(NamedTuple):
    """Shared validated source-bundle state used by install and status."""

    manifest: SkillBundleManifest
    filtered_plugin: dict[str, Any] | None
    base_version: str | None
    expected_stamp: PluginInstallStamp | None
    source_error: str | None
    plugin_json_error: str | None
    problems: tuple[BundleProblem, ...]


class ReconciliationContext(NamedTuple):
    """Reconciliation plan paired with loaded source manifests and skills."""

    plan: PstackReconciliationPlan
    loaded_manifests: LoadedManifestsResult
    source_skills: SkillsDirInspection


def compute_expected_plugin_stamp(
    source_dir: Path,
    cli_src_root: Path,
    effective_mode: EffectiveMode,
    filtered_plugin: Mapping[str, Any],
    manifest_raw_bytes: tuple[bytes | None, bytes | None],
    watched_cli_src_relpaths: Sequence[str],
    spec: PluginBundleSpec,
    fs: PluginBundleFs = DEFAULT_FS,
) -> PluginInstallStamp:
    """Computes the expected `PluginInstallStamp` routed strictly via `fs`."""
    src_path = Path(source_dir)
    cli_root = Path(cli_src_root)
    parts: list[tuple[str, bytes]] = []

    def _add_file(key: str, file_path: Path) -> None:
        try:
            parts.append((key, fs.read_bytes(file_path)))
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            pass

    for rel in watched_cli_src_relpaths:
        _add_file(f"src:{rel}", cli_root.joinpath(*rel.split("/")))
    for subdir, pattern in WATCHED_CLI_UI_ASSET_GLOBS:
        asset_dir = cli_root.joinpath(*subdir.split("/"))
        try:
            asset_names = sorted(fs.listdir(asset_dir))
        except (FileNotFoundError, NotADirectoryError):
            continue
        for asset_name in asset_names:
            if fnmatch.fnmatch(asset_name, pattern):
                _add_file(f"src:{subdir}/{asset_name}", asset_dir / asset_name)
    for rel in spec.required_plugin_files:
        if rel not in (PLUGIN_JSON_NAME, spec.sidecar_web_security_relpath):
            _add_file(f"plugin:{rel}", src_path.joinpath(*rel.split("/")))
    parts.append((
        "filtered:plugin.json",
        json.dumps(
            filtered_plugin,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8"),
    ))
    parts.append((
        "rendered:libs_catalog.json",
        json.dumps(
            spec.reusable_libs_catalog,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8"),
    ))
    for rel, raw in (
        (UPSTREAM_MANIFEST_RELPATH, manifest_raw_bytes[0]),
        (FIRST_PARTY_SHARED_MANIFEST_RELPATH, manifest_raw_bytes[1]),
    ):
        parts.append((f"manifest:{rel}", b"A" if raw is None else b"P:" + raw))
    return compute_plugin_install_stamp(
        str(filtered_plugin["version"]),
        effective_mode,
        parts,
    )


def _resolve_pstack_root(
    dest_dir: Path,
    probe: SiblingProbeResult,
) -> Path | None:
    """Resolves the sibling `pstack` root directory from `probe`, or `None`."""
    if probe.kind not in (
            "symlink",
            "reparse_point",
            "plugin_dir",
            "dir_without_plugin_json",
    ):
        return None
    if probe.kind in ("symlink", "reparse_point"):
        if not probe.target:
            return None
        raw_t = Path(probe.target)
        joined = raw_t if raw_t.is_absolute() else Path(dest_dir).parent / raw_t
        return Path(os.path.normpath(str(joined)))
    return Path(dest_dir).parent / SIBLING_PSTACK_DIR_NAME


def _scan_live_skills_dir(
    skills_dir: Path,
    fs: PluginBundleFs,
) -> tuple[set[str], bool, list[BundleProblem]]:
    """Scans `<pstack>/skills/` for valid live skill directory slugs."""
    discovered: set[str] = set()
    try:
        names = sorted(fs.listdir(skills_dir))
    except FileNotFoundError:
        return discovered, True, []
    except Exception as exc:
        return discovered, False, [
            BundleProblem(
                "pstack_live_skills_unreadable",
                str(skills_dir),
                str(exc),
            )
        ]
    problems: list[BundleProblem] = []
    for name in names:
        slug = normalize_skill_dir_slug(name)
        if slug is None:
            continue
        entry = classify_entry(skills_dir / name, fs)
        if entry.kind in ("dir", "symlink", "reparse_point"):
            discovered.add(slug)
        elif entry.kind == "error" and entry.problem is not None:
            problems.append(entry.problem)
    return discovered, False, problems


def _read_pstack_skills_json(
    skills_json: Path,
    fs: PluginBundleFs,
) -> tuple[set[str], bool, list[BundleProblem]]:
    """Parses `<pstack>/skills.json` `include_only` slugs without raising."""
    discovered: set[str] = set()
    parsed = read_json_object_no_follow(skills_json, fs)
    if isinstance(parsed, BundleProblem):
        if parsed.code == "missing_file":
            return discovered, True, []
        return discovered, False, [
            BundleProblem(
                "pstack_skills_json_unreadable",
                str(skills_json),
                parsed.detail,
            )
        ]
    entries = parsed.get("entries")
    if entries is None:
        return discovered, False, []
    if not isinstance(entries, list):
        return discovered, False, [
            BundleProblem(
                "pstack_skills_json_invalid",
                str(skills_json),
                f"Expected 'entries' list, got {type(entries).__name__}",
            )
        ]
    for entry in entries:
        if isinstance(entry, dict) and isinstance(
                inc := entry.get("include_only"), list):
            discovered.update(
                s for item in inc
                if (s := normalize_skill_dir_slug(item)) is not None)
    return discovered, False, []


def discover_live_pstack_skill_dirs(
    dest_dir: Path,
    probe: SiblingProbeResult,
    fs: PluginBundleFs = DEFAULT_FS,
) -> tuple[frozenset[str], tuple[BundleProblem, ...]]:
    """Discovers live personal `pstack` skills from sibling `skills/` & `skills.json`."""
    pstack_root = _resolve_pstack_root(dest_dir, probe)
    if pstack_root is None:
        return frozenset(), ()
    dir_slugs, skills_missing, dir_probs = _scan_live_skills_dir(
        pstack_root / SKILLS_DIR_NAME, fs)
    json_slugs, json_missing, json_probs = _read_pstack_skills_json(
        pstack_root / "skills.json", fs)
    problems = [*dir_probs, *json_probs]
    if skills_missing and json_missing and not problems:
        problems.append(
            BundleProblem(
                "pstack_live_discovery_unavailable",
                str(pstack_root),
                "Live pstack skills unavailable; using declarative manifests",
            ))
    return frozenset(dir_slugs | json_slugs), tuple(problems)


def prepare_source_bundle(
    source_dir: Path,
    cli_src_root: Path,
    effective_mode: EffectiveMode,
    spec: PluginBundleSpec,
    *,
    fs: PluginBundleFs = DEFAULT_FS,
    preloaded_ctx: ReconciliationContext | None = None,
    live_pstack_skill_dirs: frozenset[str] = frozenset(),
) -> SourceBundleResult:
    """Validates source manifests, `skills/` root, `plugin.json`, and stamp.

    Args:
        source_dir: Bundled plugin source directory.
        cli_src_root: Resolved CLI `src/` or release `lib/` directory.
        effective_mode: Resolved effective skill mode (`"bundle"` or `"omit"`).
        spec: Static plugin layout, sidecar asset, and permission spec.
        fs: Injectable filesystem seam.
        preloaded_ctx: Optional `ReconciliationContext` already loaded during
            install; when `None`, manifests and source skills are loaded here.
        live_pstack_skill_dirs: Live personal `pstack` skill dirs discovered
            next to `dest_dir` when `preloaded_ctx` is `None`.

    Returns:
        `SourceBundleResult` with `expected_stamp` populated on success or
        `None` with `source_error` set when source validation fails.
    """
    problems: list[BundleProblem] = []
    if preloaded_ctx is not None:
        loaded = preloaded_ctx.loaded_manifests
        src_skills = preloaded_ctx.source_skills
        plan_fatal = preloaded_ctx.plan.fatal
        manifest = loaded.manifest
    else:
        loaded = load_skill_bundle_manifests(source_dir, fs=fs)
        src_skills = inspect_skills_dir(source_dir, fs=fs)
        manifest = build_skill_bundle_manifest(
            loaded.manifest.upstream,
            loaded.manifest.first_party,
            live_pstack_skill_dirs=live_pstack_skill_dirs,
        )
        problems.extend(manifest.problems)
        problems.extend(src_skills.problems)
        plan_fatal = False
    missing_src: list[str] = []
    if src_skills.root_kind in ("missing", "dir") and not manifest.fatal:
        skills_dir = Path(source_dir) / SKILLS_DIR_NAME
        for name in sorted(
                manifest.allowed_skill_dirs_for_mode(effective_mode)):
            src_kind = src_skills.entries.get(name, "missing")
            if src_kind != "dir":
                missing_src.append(name)
                if preloaded_ctx is None:
                    problems.append(
                        BundleProblem(
                            "missing_source_skill_dir",
                            str(skills_dir / name),
                            f"Expected dir, found {src_kind}",
                        ))

    pj_res = load_filtered_source_plugin_json(source_dir, fs=fs)
    problems.extend(pj_res.problems)

    source_error: str | None = None
    expected_stamp: PluginInstallStamp | None = None
    if src_skills.root_kind not in ("missing", "dir"):
        source_error = "source_skills_invalid"
    elif manifest.fatal:
        source_error = "source_manifest_invalid"
    elif missing_src:
        source_error = "source_skills_invalid"
    elif pj_res.filtered is None:
        source_error = "source_plugin_json_invalid"
    elif plan_fatal:
        source_error = "plan_fatal"
    else:
        expected_stamp = compute_expected_plugin_stamp(
            source_dir,
            cli_src_root,
            effective_mode,
            pj_res.filtered,
            (loaded.upstream_raw, loaded.first_party_raw),
            WATCHED_CLI_SRC_RELPATHS,
            spec,
            fs=fs,
        )
    return SourceBundleResult(
        manifest=manifest,
        filtered_plugin=pj_res.filtered,
        base_version=pj_res.base_version,
        expected_stamp=expected_stamp,
        source_error=source_error,
        plugin_json_error=pj_res.error,
        problems=tuple(problems),
    )


def build_reconciliation_context(
    source_dir: Path,
    dest_dir: Path,
    requested_mode: object = None,
    fs: PluginBundleFs = DEFAULT_FS,
) -> ReconciliationContext:
    """Loads source/dest state and builds a `ReconciliationContext`."""
    source_path = Path(source_dir)
    dest_path = Path(dest_dir)
    probe = probe_sibling_pstack(dest_path, fs)
    decision = decide_pstack_skills_mode(requested_mode, probe.kind)
    alias_problem = check_source_dest_aliasing(source_path, dest_path, fs)
    loaded = load_skill_bundle_manifests(source_path, fs)
    live_dirs, live_problems = discover_live_pstack_skill_dirs(
        dest_path, probe, fs)
    manifest = build_skill_bundle_manifest(
        loaded.manifest.upstream,
        loaded.manifest.first_party,
        live_pstack_skill_dirs=live_dirs,
    )
    loaded = loaded._replace(manifest=manifest)
    dest_insp = inspect_skills_dir(dest_path, fs)
    src_insp = inspect_skills_dir(source_path, fs)
    plan = build_pstack_reconciliation_plan(
        source_skills_dir_str=str(source_path / SKILLS_DIR_NAME),
        dest_skills_dir_str=str(dest_path / SKILLS_DIR_NAME),
        path_sep=os.sep,
        probe=probe,
        decision=decision,
        alias_problem=alias_problem,
        manifest=manifest,
        dest_skills=dest_insp,
        source_skills=src_insp,
        extra_problems=live_problems,
    )
    return ReconciliationContext(
        plan=plan,
        loaded_manifests=loaded,
        source_skills=src_insp,
    )


def plan_pstack_reconciliation(
    source_dir: Path,
    dest_dir: Path,
    requested_mode: object = None,
    fs: PluginBundleFs = DEFAULT_FS,
) -> PstackReconciliationPlan:
    """Gathers probe, manifest, and directory inspections into a plan."""
    return build_reconciliation_context(
        source_dir,
        dest_dir,
        requested_mode=requested_mode,
        fs=fs,
    ).plan


def inspect_required_files(
    dest_dir: Path,
    required_files: Sequence[str],
    fs: PluginBundleFs,
) -> tuple[bool, list[str], list[str], list[BundleProblem]]:
    """Checks `dest_dir` and required files via `classify_entry`."""
    present_files: list[str] = []
    missing_files: list[str] = []
    problems: list[BundleProblem] = []
    for rel in required_files:
        entry = classify_entry(dest_dir / rel, fs)
        if entry.problem is not None:
            problems.append(entry.problem)
        (present_files if entry.kind == "file" else missing_files).append(rel)
    dest_entry = classify_entry(dest_dir, fs)
    if dest_entry.problem is not None:
        problems.append(dest_entry.problem)
    installed = dest_entry.kind in (
        "dir",
        "symlink",
        "reparse_point",
    ) and not missing_files
    return installed, present_files, missing_files, problems


def read_installed_stamp(
    dest_dir: Path,
    fs: PluginBundleFs,
) -> tuple[str | None, ParsedPluginStamp, list[BundleProblem]]:
    """Reads and classifies `<dest_dir>/plugin.json`'s `version` stamp."""
    problems: list[BundleProblem] = []
    installed_doc = read_json_object_no_follow(dest_dir / PLUGIN_JSON_NAME, fs)
    if isinstance(installed_doc, BundleProblem):
        raw_version: Any = None
        if installed_doc.code != "missing_file":
            problems.append(installed_doc)
    else:
        raw_version = installed_doc.get("version")
    parsed = parse_plugin_install_stamp(raw_version)
    version_str = raw_version if isinstance(raw_version, str) else None
    return version_str, parsed, problems
