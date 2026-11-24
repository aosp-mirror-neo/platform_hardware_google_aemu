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
"""Public facade and orchestration entrypoints for `aemu-harness` bundles.

`plugin_installer.py` imports only `install.plugin_bundle` lazily so CLI
startup stays free of reconciliation modules while exposing a single curated
surface to external callers.
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any, NamedTuple

from install.plugin_bundle_copy import (
    copy_plugin_tree,
    install_sidecar_web_security,
    invalidate_installed_stamp,
    prune_dest_skills,
    render_plugin_file,
    write_final_plugin_manifest,
)
from install.plugin_bundle_core import (
    ModeDecision,
    PstackReconciliationPlan,
    RefreshDecision,
    decide_pstack_skills_mode,
    evaluate_refresh_due,
)
from install.plugin_bundle_fs import (
    DEFAULT_FS,
    PluginBundleFs,
    inspect_skills_dir,
    probe_sibling_pstack,
)
from install.plugin_bundle_manifest import (
    SkillBundleManifest,
    SkillManifest,
    SkillManifestEntry,
    SkillSlugEntry,
    UpstreamEntry,
    UpstreamManifest,
    build_skill_bundle_manifest,
    parse_first_party_shared_manifest,
    parse_upstream_manifest,
)
from install.plugin_bundle_ops import (
    build_reconciliation_context,
    compute_expected_plugin_stamp,
    inspect_required_files,
    plan_pstack_reconciliation,
    prepare_source_bundle,
    read_installed_stamp,
)
from install.plugin_bundle_stamp import (
    ALLOWED_PLUGIN_JSON_KEYS,
    FIRST_PARTY_SHARED_MANIFEST_RELPATH,
    REFRESH_DUE,
    REFRESH_NOT_DUE,
    REFRESH_UNKNOWN,
    UPSTREAM_MANIFEST_RELPATH,
    WATCHED_CLI_SRC_RELPATHS,
    WATCHED_CLI_UI_ASSET_GLOBS,
    BundleProblem,
    DecisionOrigin,
    EffectiveMode,
    EntryKind,
    FilteredManifestResult,
    InstallOutcome,
    ParsedPluginStamp,
    PluginBundleSpec,
    PluginInstallStamp,
    RefreshState,
    SiblingKind,
    StampKind,
    compute_plugin_install_stamp,
    filter_plugin_manifest,
    format_invalidated_version,
    is_valid_skill_dir_name,
    parse_plugin_install_stamp,
)

__all__: tuple[str, ...] = (
    "ALLOWED_PLUGIN_JSON_KEYS",
    "DEFAULT_FS",
    "FIRST_PARTY_SHARED_MANIFEST_RELPATH",
    "REFRESH_DUE",
    "REFRESH_NOT_DUE",
    "REFRESH_UNKNOWN",
    "UPSTREAM_MANIFEST_RELPATH",
    "WATCHED_CLI_SRC_RELPATHS",
    "WATCHED_CLI_UI_ASSET_GLOBS",
    "BundleProblem",
    "DecisionOrigin",
    "EffectiveMode",
    "EntryKind",
    "FilteredManifestResult",
    "InstallExecutionResult",
    "InstallOutcome",
    "ModeDecision",
    "ParsedPluginStamp",
    "PluginBundleFs",
    "PluginBundleSpec",
    "PluginInstallStamp",
    "PstackReconciliationPlan",
    "RefreshDecision",
    "RefreshState",
    "SiblingKind",
    "SkillBundleManifest",
    "SkillManifest",
    "SkillManifestEntry",
    "SkillSlugEntry",
    "StampKind",
    "StatusInspectionResult",
    "UpstreamEntry",
    "UpstreamManifest",
    "build_skill_bundle_manifest",
    "compute_expected_plugin_stamp",
    "compute_plugin_install_stamp",
    "decide_pstack_skills_mode",
    "evaluate_refresh_due",
    "execute_reconciled_install",
    "filter_plugin_manifest",
    "format_invalidated_version",
    "inspect_installed_plugin_status",
    "is_valid_skill_dir_name",
    "parse_first_party_shared_manifest",
    "parse_plugin_install_stamp",
    "parse_upstream_manifest",
    "plan_pstack_reconciliation",
)


class InstallExecutionResult(NamedTuple):
    """Outcome of `execute_reconciled_install` with a mutable report dict."""

    report: dict[str, Any]
    problems: tuple[BundleProblem, ...]
    outcome: InstallOutcome


class StatusInspectionResult(NamedTuple):
    """Outcome of `inspect_installed_plugin_status` with a mutable status."""

    status: dict[str, Any]
    problems: tuple[BundleProblem, ...]
    error: str | None = None


def _build_install_result(
    *,
    dest_dir: Path,
    resolved_cli: str,
    installed: bool,
    outcome: InstallOutcome,
    installed_files: list[str],
    pstack_meta: dict[str, Any],
    problems: list[BundleProblem],
    error: str | None = None,
    extra_problem: dict[str, str] | None = None,
) -> InstallExecutionResult:
    serialized = [p._asdict() for p in problems]
    if extra_problem is not None:
        serialized.append(extra_problem)
    pstack_meta["problems"] = serialized
    report: dict[str, Any] = {
        "installed": installed,
        "plugin_dir": str(dest_dir),
        "cli_command": resolved_cli,
        "installed_files": installed_files,
        "pstack_skills": pstack_meta,
    }
    if error is not None:
        report["error"] = error
    return InstallExecutionResult(
        report=report,
        problems=tuple(problems),
        outcome=outcome,
    )


def execute_reconciled_install(
    *,
    src_dir: Path,
    dest_dir: Path,
    cli_root: Path,
    resolved_cli: str,
    requested_mode: object,
    spec: PluginBundleSpec,
    fallback_web_security_src: Path,
    fs: PluginBundleFs = DEFAULT_FS,
) -> InstallExecutionResult:
    """Executes reconciled install and captures inner failures cleanly.

    Args:
        src_dir: Validated bundled plugin source directory.
        dest_dir: Target plugin installation directory.
        cli_root: Resolved CLI `src/` or release `lib/` directory.
        resolved_cli: Executable CLI command string rendered into hooks/MCP.
        requested_mode: Requested `pstack_skills` mode (`None`/`auto`/explicit).
        spec: Static plugin layout, sidecar asset, and permission spec.
        fallback_web_security_src: Fallback `core/web/security.py` path.
        fs: Injectable filesystem seam.

    Returns:
        An `InstallExecutionResult` carrying the plain mutable report dict,
        all recorded `BundleProblem`s, and the terminal outcome tag.
    """
    pruned: list[str] = []
    installed_files: list[str] = []
    problems: list[BundleProblem] = []
    pstack_meta: dict[str, Any] = {
        "requested_mode":
            "auto" if requested_mode is None else str(requested_mode),
        "effective_mode":
            None,
        "decision_origin":
            None,
        "sibling_kind":
            "unknown",
        "sibling_target":
            None,
        "pruned":
            pruned,
        "problems": [],
    }
    try:
        ctx = build_reconciliation_context(
            src_dir,
            dest_dir,
            requested_mode=requested_mode,
            fs=fs,
        )
        plan = ctx.plan
        problems.extend(plan.problems)
        pstack_meta.update({
            "requested_mode": plan.requested_mode,
            "effective_mode": plan.effective_mode,
            "decision_origin": plan.decision_origin,
            "sibling_kind": plan.sibling_kind,
            "sibling_target": plan.sibling_target,
        })
        prepared = prepare_source_bundle(
            src_dir,
            cli_root,
            plan.effective_mode,
            spec,
            fs=fs,
            preloaded_ctx=ctx,
        )
        problems.extend(prepared.problems)
        if prepared.filtered_plugin is None or prepared.expected_stamp is None:
            return _build_install_result(
                dest_dir=dest_dir,
                resolved_cli=resolved_cli,
                installed=False,
                outcome="refused",
                installed_files=installed_files,
                pstack_meta=pstack_meta,
                problems=problems,
                error=prepared.plugin_json_error or plan.fatal_error,
            )

        inv_err = invalidate_installed_stamp(
            dest_dir,
            str(prepared.filtered_plugin["version"]),
            fs=fs,
        )
        if inv_err is not None:
            problems.append(inv_err)
            return _build_install_result(
                dest_dir=dest_dir,
                resolved_cli=resolved_cli,
                installed=False,
                outcome="refused",
                installed_files=installed_files,
                pstack_meta=pstack_meta,
                problems=problems,
                error=(f"Could not invalidate installed plugin.json "
                       f"({inv_err.path}): {inv_err.detail}"),
            )

        prune_res = prune_dest_skills(
            dest_dir,
            plan.paths_to_prune,
            skills_root_kind=plan.skills_root_kind,
            fs=fs,
        )
        pruned.extend(prune_res.pruned)
        problems.extend(prune_res.problems)

        render_cb = functools.partial(
            render_plugin_file,
            resolved_cli=resolved_cli,
            cli_root=cli_root,
            spec=spec,
            fs=fs,
        )
        copy_res = copy_plugin_tree(src_dir, dest_dir, plan, render_cb, fs=fs)
        installed_files.extend(copy_res.installed_files)
        problems.extend(copy_res.problems)
        if copy_res.error is not None:
            raise copy_res.error

        installed_files.append(
            install_sidecar_web_security(
                cli_root,
                dest_dir,
                spec,
                fallback_web_security_src,
                fs,
            ))
        had_skipped_writes = copy_res.skipped_any or any(
            name in plan.allowed_skill_dirs for name in plan.skills_to_skip)
        installed_files.append(
            write_final_plugin_manifest(
                dest_dir,
                prepared.filtered_plugin,
                prepared.expected_stamp,
                had_skipped_writes,
                fs,
            ))
        return _build_install_result(
            dest_dir=dest_dir,
            resolved_cli=resolved_cli,
            installed=True,
            outcome="installed",
            installed_files=installed_files,
            pstack_meta=pstack_meta,
            problems=problems,
        )
    except Exception as exc:
        err = f"Plugin install failed: {type(exc).__name__}: {exc}"
        return _build_install_result(
            dest_dir=dest_dir,
            resolved_cli=resolved_cli,
            installed=False,
            outcome="failed",
            installed_files=installed_files,
            pstack_meta=pstack_meta,
            problems=problems,
            error=err,
            extra_problem={
                "code": "install_exception",
                "path": str(dest_dir),
                "detail": err,
            },
        )


def inspect_installed_plugin_status(
    *,
    dest_dir: Path,
    src_dir: Path | None,
    cli_root: Path,
    cli_command: str,
    spec: PluginBundleSpec,
    fs: PluginBundleFs = DEFAULT_FS,
) -> StatusInspectionResult:
    """Inspects an installed plugin directory and evaluates refresh status.

    Args:
        dest_dir: Target plugin installation directory.
        src_dir: Validated bundled plugin source directory, or `None` if absent.
        cli_root: Resolved CLI `src/` or release `lib/` directory.
        cli_command: Resolved CLI command string for reporting.
        spec: Static plugin layout and sidecar asset spec.
        fs: Injectable filesystem seam.

    Returns:
        A `StatusInspectionResult` carrying the plain mutable status dict,
        all recorded `BundleProblem`s, and an optional fatal exception string.
    """
    problems: list[BundleProblem] = []
    status: dict[str, Any] = {
        "installed": False,
        "plugin_dir": str(dest_dir),
        "present_files": [],
        "missing_files": list(spec.required_plugin_files),
        "cli_command": cli_command,
        "installed_version": None,
        "stamp_kind": "unknown",
        "stamped_mode": None,
        "sibling_kind": "unknown",
        "sibling_target": None,
        "probed_mode": None,
        "expected_version": None,
        "refresh_due": REFRESH_UNKNOWN,
        "refresh_reason": "status_exception",
        "problems": [],
    }
    try:
        installed, present_files, missing_files, req_problems = (
            inspect_required_files(dest_dir, spec.required_plugin_files, fs))
        problems.extend(req_problems)
        status.update({
            "installed": installed,
            "present_files": present_files,
            "missing_files": missing_files,
        })

        probe = probe_sibling_pstack(dest_dir, fs=fs)
        decision = decide_pstack_skills_mode("auto", probe.kind)
        problems.extend(probe.problems)
        installed_version, parsed, stamp_problems = read_installed_stamp(
            dest_dir, fs)
        problems.extend(stamp_problems)
        dest_skills = inspect_skills_dir(dest_dir, fs=fs)
        problems.extend(dest_skills.problems)

        expected_stamp: PluginInstallStamp | None = None
        manifest: SkillBundleManifest | None = None
        source_error: str | None = None
        if src_dir is None:
            source_error = "source_plugin_dir_not_found"
        else:
            prepared = prepare_source_bundle(
                src_dir,
                cli_root,
                decision.effective_mode,
                spec,
                fs=fs,
            )
            problems.extend(prepared.problems)
            manifest = prepared.manifest
            expected_stamp = prepared.expected_stamp
            source_error = prepared.source_error

        refresh = evaluate_refresh_due(
            installed,
            parsed,
            expected_stamp,
            source_error,
            manifest,
            decision.effective_mode,
            dest_skills.root_kind,
            dest_skills.entries,
        )
        status.update({
            "installed_version": installed_version,
            "stamp_kind": parsed.kind,
            "stamped_mode": parsed.effective_mode,
            "sibling_kind": probe.kind,
            "sibling_target": probe.target,
            "probed_mode": decision.effective_mode,
            "expected_version":
                (expected_stamp.format() if expected_stamp is not None else None
                ),
            "refresh_due": refresh.refresh_due,
            "refresh_reason": refresh.refresh_reason,
            "problems": [p._asdict() for p in problems],
        })
        return StatusInspectionResult(status=status, problems=tuple(problems))
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        status["refresh_due"] = REFRESH_UNKNOWN
        status["refresh_reason"] = "status_exception"
        status["problems"] = [p._asdict() for p in problems] + [{
            "code": "status_exception",
            "path": str(dest_dir),
            "detail": err,
        }]
        return StatusInspectionResult(
            status=status,
            problems=tuple(problems),
            error=err,
        )
