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
"""Pure reconciliation planning, mode decision, and refresh-due evaluation.

Takes plain values only: standard-library imports plus sibling pure modules
`plugin_bundle_stamp` and `plugin_bundle_manifest`, zero filesystem-capable
imports or names, zero `__file__`, and zero import-time side effects.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from install.plugin_bundle_manifest import SkillBundleManifest
from install.plugin_bundle_stamp import (
    REFRESH_DUE,
    REFRESH_NOT_DUE,
    REFRESH_UNKNOWN,
    SIBLING_PRESENT_KINDS,
    SKILLS_DIR_NAME,
    BundleProblem,
    DecisionOrigin,
    EffectiveMode,
    EntryKind,
    ParsedPluginStamp,
    PluginInstallStamp,
    RefreshState,
    SiblingKind,
    is_effective_mode,
)


class ModeDecision(NamedTuple):
    """Resolved effective mode (`bundle` or `omit`) and its origin."""

    requested_mode: str
    effective_mode: EffectiveMode
    decision_origin: DecisionOrigin
    problems: tuple[BundleProblem, ...] = ()


class SiblingProbeResult(NamedTuple):
    """Result of probing the sibling `pstack` entry next to the destination."""

    kind: SiblingKind
    target: str | None = None
    problems: tuple[BundleProblem, ...] = ()


class SkillsDirInspection(NamedTuple):
    """Non-link-following inspection of `<base_dir>/skills` and children."""

    root_kind: EntryKind
    entries: Mapping[str, EntryKind]
    problems: tuple[BundleProblem, ...] = ()


class RefreshDecision(NamedTuple):
    """Three-valued refresh-due verdict (`due`, `not_due`, or `unknown`)."""

    refresh_due: RefreshState
    refresh_reason: str


class PruneResult(NamedTuple):
    """Outcome of pruning targeted colliding/retired skill entries."""

    pruned: tuple[str, ...] = ()
    problems: tuple[BundleProblem, ...] = ()


class PstackReconciliationPlan(NamedTuple):
    """Complete reconciliation plan produced before any destination mutation."""

    requested_mode: str
    effective_mode: EffectiveMode
    decision_origin: DecisionOrigin
    sibling_kind: SiblingKind
    sibling_target: str | None
    manifest: SkillBundleManifest
    allowed_skill_dirs: frozenset[str]
    skills_to_copy: tuple[str, ...]
    skills_to_skip: tuple[str, ...]
    paths_to_prune: tuple[str, ...]
    skills_root_kind: EntryKind
    skills_root_blocked: bool
    source_skills_kind: EntryKind
    fatal_error: str | None
    problems: tuple[BundleProblem, ...]

    @property
    def fatal(self) -> bool:
        """Returns True iff install must refuse before mutating `dest_dir`."""
        return self.fatal_error is not None


def decide_pstack_skills_mode(
    requested_mode: object,
    sibling_kind: SiblingKind,
) -> ModeDecision:
    """Resolves `requested_mode` and `sibling_kind` into an effective mode.

    Args:
        requested_mode: Explicit mode (`"bundle"`/`"omit"`), `"auto"`, `None`
            (treated as `"auto"`), or an invalid caller value.
        sibling_kind: Classification of the adjacent `pstack` entry.

    Returns:
        `ModeDecision` carrying the resolved effective mode, decision origin,
        and an `invalid_requested_mode` problem when falling back to probe.
    """
    probed: EffectiveMode = ("omit" if sibling_kind in SIBLING_PRESENT_KINDS
                             else "bundle")
    if requested_mode is None or requested_mode == "auto":
        return ModeDecision(
            requested_mode="auto",
            effective_mode=probed,
            decision_origin="probe",
        )
    if is_effective_mode(requested_mode):
        return ModeDecision(
            requested_mode=requested_mode,
            effective_mode=requested_mode,
            decision_origin="argument",
        )
    problem = BundleProblem(
        "invalid_requested_mode",
        "pstack_skills",
        (f"Unknown pstack_skills mode {requested_mode!r}; expected 'auto', "
         f"'bundle', or 'omit' (falling back to probed mode {probed!r})"),
    )
    return ModeDecision(
        requested_mode=str(requested_mode),
        effective_mode=probed,
        decision_origin="probe",
        problems=(problem,),
    )


def build_pstack_reconciliation_plan(
    *,
    source_skills_dir_str: str,
    dest_skills_dir_str: str,
    path_sep: str,
    probe: SiblingProbeResult,
    decision: ModeDecision,
    alias_problem: BundleProblem | None,
    manifest: SkillBundleManifest,
    dest_skills: SkillsDirInspection,
    source_skills: SkillsDirInspection,
    extra_problems: tuple[BundleProblem, ...] = (),
) -> PstackReconciliationPlan:
    """Pure planner combining probe, manifest, and directory inspections."""
    problems: list[BundleProblem] = list(probe.problems + extra_problems +
                                         decision.problems + manifest.problems +
                                         dest_skills.problems +
                                         source_skills.problems)
    if alias_problem is not None:
        problems.append(alias_problem)

    dest_blocked = dest_skills.root_kind not in ("missing", "dir")
    allowed = manifest.allowed_skill_dirs_for_mode(decision.effective_mode)
    known = manifest.active_skill_dirs | manifest.retired_skill_dirs
    to_copy: list[str] = []
    to_skip: list[str] = []
    for name, item_kind in sorted(source_skills.entries.items()):
        if item_kind != "dir":
            continue
        dest_entry_kind = dest_skills.entries.get(name, "missing")
        if (name in allowed and not dest_blocked and
                dest_entry_kind in ("missing", "dir")):
            to_copy.append(name)
            continue
        to_skip.append(name)
        if name in allowed and not dest_blocked:
            problems.append(
                BundleProblem(
                    "copy_target_not_dir",
                    f"{dest_skills_dir_str}{path_sep}{name}",
                    f"Found {dest_entry_kind}",
                ))
        elif name not in known:
            problems.append(
                BundleProblem(
                    "unlisted_source_skill_dir",
                    f"{SKILLS_DIR_NAME}/{name}",
                    "Unlisted skill skipped",
                ))

    missing_src: list[str] = []
    if source_skills.root_kind in ("missing", "dir") and not manifest.fatal:
        for name in sorted(allowed):
            src_kind = source_skills.entries.get(name, "missing")
            if src_kind != "dir":
                missing_src.append(name)
                problems.append(
                    BundleProblem(
                        "missing_source_skill_dir",
                        f"{source_skills_dir_str}{path_sep}{name}",
                        f"Expected dir, found {src_kind}",
                    ))

    fatal_error: str | None = None
    if alias_problem is not None:
        fatal_error = f"{alias_problem.detail} ({alias_problem.path})"
    elif source_skills.root_kind not in ("missing", "dir"):
        fatal_error = (
            f"Invalid source skills directory ({source_skills_dir_str}): "
            f"found {source_skills.root_kind}")
    elif manifest.fatal_problem is not None:
        fatal_error = (f"Invalid manifest {manifest.fatal_problem.path}: "
                       f"{manifest.fatal_problem.detail}")
    elif missing_src:
        first_name = missing_src[0]
        first_kind = source_skills.entries.get(first_name, "missing")
        fatal_error = (f"Missing active source skill directory "
                       f"({source_skills_dir_str}{path_sep}{first_name}): "
                       f"found {first_kind}, expected a regular directory")

    paths_to_prune: tuple[str, ...] = ()
    if fatal_error is None and dest_skills.root_kind == "dir":
        prune_targets = manifest.prune_target_dirs_for_mode(
            decision.effective_mode)
        paths_to_prune = tuple(f"{dest_skills_dir_str}{path_sep}{name}"
                               for name in sorted(prune_targets)
                               if name in dest_skills.entries)

    return PstackReconciliationPlan(
        requested_mode=decision.requested_mode,
        effective_mode=decision.effective_mode,
        decision_origin=decision.decision_origin,
        sibling_kind=probe.kind,
        sibling_target=probe.target,
        manifest=manifest,
        allowed_skill_dirs=allowed,
        skills_to_copy=tuple(to_copy),
        skills_to_skip=tuple(to_skip),
        paths_to_prune=paths_to_prune,
        skills_root_kind=dest_skills.root_kind,
        skills_root_blocked=dest_blocked,
        source_skills_kind=source_skills.root_kind,
        fatal_error=fatal_error,
        problems=tuple(problems),
    )


def evaluate_refresh_due(
    installed_present: bool,
    parsed_stamp: ParsedPluginStamp,
    expected_stamp: PluginInstallStamp | None,
    source_error: str | None,
    manifest: SkillBundleManifest | None,
    probed_mode: EffectiveMode,
    skills_root_kind: EntryKind,
    dest_skill_entry_kinds: Mapping[str, EntryKind],
) -> RefreshDecision:
    """Evaluates whether an installed plugin requires a refresh.

    Args:
        installed_present: Whether required destination files are present.
        parsed_stamp: Parsed installed `plugin.json` version classification.
        expected_stamp: Expected stamp for current source, or `None` if source
            validation failed.
        source_error: Reason code when `expected_stamp` or `manifest` is `None`.
        manifest: Combined source skill manifest, or `None` when unavailable.
        probed_mode: Effective mode probed from sibling `pstack`.
        skills_root_kind: Non-link-following kind of `<dest>/skills`.
        dest_skill_entry_kinds: Map of direct `<dest>/skills` child kinds.

    Returns:
        `RefreshDecision` with `refresh_due` in `{"due", "not_due", "unknown"}`.
    """
    if expected_stamp is None or manifest is None:
        return RefreshDecision(
            REFRESH_UNKNOWN,
            source_error or "source_unavailable",
        )
    if not installed_present:
        return RefreshDecision(REFRESH_DUE, "missing_required_files")
    if skills_root_kind not in ("missing", "dir"):
        return RefreshDecision(REFRESH_DUE, "skills_root_not_dir")
    if parsed_stamp.kind != "current" or parsed_stamp.stamp is None:
        return RefreshDecision(REFRESH_DUE, f"stamp_{parsed_stamp.kind}")
    if parsed_stamp.stamp.effective_mode != probed_mode:
        return RefreshDecision(REFRESH_DUE, "mode_mismatch")
    if parsed_stamp.stamp != expected_stamp:
        return RefreshDecision(REFRESH_DUE, "stamp_mismatch")

    expected_active = manifest.allowed_skill_dirs_for_mode(
        parsed_stamp.stamp.effective_mode)
    if skills_root_kind == "missing":
        if expected_active:
            return RefreshDecision(REFRESH_DUE, "missing_active_skills")
        return RefreshDecision(REFRESH_NOT_DUE, "up_to_date")
    for name in sorted(expected_active):
        kind = dest_skill_entry_kinds.get(name, "missing")
        if kind == "missing":
            return RefreshDecision(REFRESH_DUE, f"missing_active_skill:{name}")
        if kind != "dir":
            return RefreshDecision(REFRESH_DUE, f"non_dir_skill_entry:{name}")
    for name in sorted(
            manifest.prune_target_dirs_for_mode(
                parsed_stamp.stamp.effective_mode)):
        if dest_skill_entry_kinds.get(name, "missing") != "missing":
            prefix = ("retired_skill_present"
                      if name in manifest.retired_skill_dirs else
                      "colliding_skill_present")
            return RefreshDecision(REFRESH_DUE, f"{prefix}:{name}")
    return RefreshDecision(REFRESH_NOT_DUE, "up_to_date")


def build_initial_pstack_meta(
    requested_mode: object,
    pruned: list[str],
) -> dict[str, Any]:
    """Builds the default mutable `pstack_skills` report metadata dict."""
    return {
        "requested_mode":
            "auto" if requested_mode is None else str(requested_mode),
        "effective_mode": None,
        "decision_origin": None,
        "sibling_kind": "unknown",
        "sibling_target": None,
        "pruned": pruned,
        "problems": [],
    }


def build_initial_status_dict(
    dest_dir_str: str,
    cli_command: str,
    required_plugin_files: Sequence[str],
) -> dict[str, Any]:
    """Builds the default mutable status dict before inspection runs."""
    return {
        "installed": False,
        "plugin_dir": dest_dir_str,
        "present_files": [],
        "missing_files": list(required_plugin_files),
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
