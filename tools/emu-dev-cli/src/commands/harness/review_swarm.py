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

"""8-Specialist Single-Wave Parallel Code-Review Swarm for the AEMU Harness.

Coordinates specialist prompt generation, `run_workflow` script synthesis, and
bundle preparation atop `review_targets` (diff/Gerrit/Git target discovery) and
`review_aggregation` (diff-boundary filtering and Gerrit review payloads).
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from commands.harness.ledger import get_harness_base_dir
from commands.harness.review_aggregation import (
    SHORT_ID_DISPLAY_LEN,
    SPECIALIST_FINDING_ITEM_SCHEMA,
    SPECIALIST_OUTPUT_SCHEMA,
    build_gerrit_review_payload,
    filter_and_aggregate_findings,
    render_review_swarm_markdown,
)
from commands.harness.review_gate_diff import (
    extract_manifest_diff_text,
    filter_unified_diff_to_lines,
    incremental_changed_lines,
    resolve_manifest_removed_lines,
)
from commands.harness.review_gate_v2 import (
    CODE_REVIEW_EXTENSIONS,
    LITE_SWARM_MAX_CODE_LINES,
    VERIFIER_SCHEMA,
    apply_verifier_decisions,
    apply_verifier_to_specialist_outputs,
    build_enclosing_file_context,
    build_refutation_verifier_prompt,
    classify_review_risk_tier,
    collect_blocking_candidates,
    normalize_stage1_outputs,
    resolve_manifest_commit_dialect,
    run_deterministic_stage0,
)
from commands.harness.review_history import (
    INCREMENTAL_PASS_MODEL,
    apply_incremental_history,
    build_wave_metrics,
    persist_iteration_and_metrics,
)
from commands.harness.review_swarm_artifacts import write_review_swarm_verdict_artifacts
from commands.harness.review_swarm_status import (
    REVIEW_SWARM_SUBDIR,
    write_completed_swarm_status,
    write_initial_swarm_status,
)
from commands.harness.review_swarm_template import (
    COMMIT_AUDITOR_FOCUS,
    SHARED_SPECIALIST_RULES as SHARED_SPECIALIST_RULES,
    WORKFLOW_SCRIPT_TEMPLATE as WORKFLOW_SCRIPT_TEMPLATE,
    build_prior_context_section,
    format_commit_auditor_guidance as format_commit_auditor_guidance,
    format_removed_lines_allowlist_section,
)
from commands.harness.review_targets import (
    COMMIT_MSG_FILE,
    DEFAULT_GERRIT_HOST,
    atomic_write_text,
    build_swarm_target_dir_name,
    extract_bug_ids_from_commit_msg,
    fetch_gerrit_cl_target,
    fetch_git_commit_target,
    parse_cl_identifier,
    parse_unified_diff_changed_lines,
    resolve_git_repo_dir,
    serialize_changed_lines,
)
from core.actor_policy import (
    ActorPolicy,
    resolve_actor_policy,
    resolve_expected_review_verdict_filename,
)
from lib.commit_dialect_inputs import (
    expand_repo_path,
    optional_repo_path,
    select_target_repo_path,
)
from lib.formal.receipt_schema import sanitize_target_id
from lib.formal.reliability_checks import (
    format_reliability_checks_section,
    match_reliability_checks_by_specialist,
)
from lib.goldfish_libs_catalog import REUSABLE_LIBS_CATALOG

MAX_SWARM_CONCURRENCY: int = 8
COMMIT_AUDITOR_NAME: str = "commit-and-bug-auditor"

_REUSABLE_LIBS_PROMPT_LIST: str = ", ".join(
    f"`{entry['namespace']}` in `{entry['bazel_target']}` `{entry['header']}`"
    for entry in REUSABLE_LIBS_CATALOG
)

REVIEW_SWARM_SPECIALISTS: List[Dict[str, str]] = [
    {
        "name": "commit-and-bug-auditor",
        "role": "Commit & Bug Auditor",
        "model": "flash",
        "workflow_mapping": "create-commit / amend-commit",
        "focus": COMMIT_AUDITOR_FOCUS,
    },
    {
        "name": "duplication-and-reuse-auditor",
        "role": "Duplication & Reuse Auditor",
        "model": "inherit",
        "workflow_mapping": "review-duplication",
        "focus": (
            "Enumerate every new class, helper, parser, server, client, QOM type, or `Fake*` "
            "test double in the diff (production and test code included) and check "
            "`//emulator/libs/*` "
            f"({_REUSABLE_LIBS_PROMPT_LIST}), "
            "`aemu`, Abseil, `third_party/qemu` base classes (e.g., `TYPE_VIRTIO_INPUT_HID`), "
            "and sibling plugin devices for existing implementations. Set `checked_count` to "
            "the number of new abstractions audited and `duplicate_count` to the number of "
            "duplicates found."
        ),
    },
    {
        "name": "modularity-auditor",
        "role": "Modularity Auditor",
        "model": "inherit",
        "workflow_mapping": "review-modularity",
        "focus": (
            "Audit added/modified functions and classes for modularity (`review-modularity`): "
            "flag god functions (>50 lines or mixing multiple responsibilities), high cyclomatic "
            "complexity, and monolithic classes/files that should be decomposed into focused helpers."
        ),
    },
    {
        "name": "control-flow-auditor",
        "role": "Control-Flow, Contracts & QEMU Parity Auditor",
        "model": "inherit",
        "workflow_mapping": "review-control-flow",
        "focus": (
            "Audit added/modified code for (1) functional logic, off-by-one, wrong state-machine "
            "transitions, wrong API/caller contracts, broken `BUILD.bazel` target dependencies, "
            "and QEMU/VirtIO device parity (missing `QemuInputHandler` HMP/QMP/VNC wiring across "
            "x86_64/ARM64, advertised `EV_*` capability without a handler, missing `runstate_get()` "
            "pause guard or `active_generation` reset resync, and silent cross-device snapshot load "
            "mismatches; use category `logic`, `contracts`, or `build` and `severity: \"blocking\"` "
            "for verified defects), and (2) control-flow complexity (`review-control-flow`: 3+ "
            "levels of nested conditionals/loops, missing early-return guard clauses, complex "
            "compound boolean expressions; use category `complexity` and `severity: \"warning\"` "
            "or `\"nit\"`)."
        ),
    },
    {
        "name": "constants-auditor",
        "role": "Named Constants Auditor",
        "model": "flash",
        "workflow_mapping": "review-constants",
        "focus": (
            "Audit added/modified code for unnamed magic numbers, hardcoded timeout/buffer/port "
            "literals, repeated string literals, or raw ints/strings where a named `constexpr` "
            "constant or enum belongs (`review-constants`)."
        ),
    },
    {
        "name": "unicode-and-platform-auditor",
        "role": "Unicode & Platform Auditor",
        "model": "inherit",
        "workflow_mapping": "review-unicode",
        "focus": (
            "Audit added/modified code for cross-platform UTF-8 and Windows safety (`review-unicode`): "
            "(1) require `android::base::file` (`//emulator/libs/file`, `goldfish/file/file.h`) in `goldfish` "
            "or `android/utils/file_io.h` in `external/qemu` instead of `std::ifstream`/`std::ofstream`/`fopen`; "
            "(2) require `cc_binary_with_manifest` (`load(\"//emulator/tools:cc_binary_with_manifest.bzl\", "
            "\"cc_binary_with_manifest\")`) instead of raw `cc_binary` (unless `linkshared = True`) in `goldfish` "
            "`BUILD` files (`b/572839247`); (3) require non-ASCII (`\"测试_🚀_é\"`) unit test coverage for new "
            "path/string handling."
        ),
    },
    {
        "name": "error-messages-and-statusor-auditor",
        "role": "Error Messages & StatusOr Auditor",
        "model": "inherit",
        "workflow_mapping": "go/error-messages + go/totw/181",
        "focus": (
            "Enumerate every error/warning/status site in the diff (`absl::*Error`, `Status(`, "
            "`LOG(ERROR/WARNING)`, CLI stderr, `raise`, `return Error`) against `go/error-messages` "
            "(TotT 607): each must state (a) what operation failed, (b) why (underlying errno/uv/curl/HTTP "
            "detail), (c) offending value + expected boundary without leaking secrets, and (d) actionable "
            "next step, using specific canonical `absl::StatusCode` values. Also enforce TotW 181 "
            "(`go/totw/181`) on `absl::StatusOr`: forbid Hungarian `_or` / `maybe_` variable names, "
            "verify `.ok()`, and access via `*var` / `var->`. Set `checked_count` to the total error/StatusOr "
            "sites audited and `finding_count` to the number of violations."
        ),
    },
    {
        "name": "concurrency-and-safety-auditor",
        "role": "Concurrency & Memory Safety Auditor",
        "model": "inherit",
        "workflow_mapping": "concurrency-and-raii",
        "focus": (
            "Audit added/modified code for thread safety, lock discipline (deadlocks, unlocked shared "
            "state, TSAN data races, BQL `RecursiveScopedVmLock` in QEMU), RAII resource/FD/handle "
            "lifetimes, integer overflow/narrowing casts on buffer sizes, and null/bounds safety."
        ),
    },
]


def build_specialist_prompts(
    target_manifest: Dict[str, Any],
    repo_dir: Optional[str | Path] = None,
) -> List[Dict[str, Any]]:
    """Constructs the non-overlapping specialist definitions with embedded diff context."""
    is_incremental = target_manifest.get("review_scope") == "incremental"
    risk_tier = str(target_manifest.get("risk_tier") or "full")
    if risk_tier in ("stage0_only", "stage0_blocked"):
        return []
    changed_map = target_manifest.get("changed_lines_by_file") or {}
    diff_text = target_manifest.get("diff_text") or ""
    removed_map = resolve_manifest_removed_lines(target_manifest)
    prior_map = target_manifest.get("prior_specialist_feedback") or {}
    msg_changed = bool(target_manifest.get("commit_msg_changed"))
    if is_incremental and not changed_map and not removed_map and not msg_changed and not any(prior_map.values()):
        return []

    changed_json = json.dumps(changed_map, indent=2, ensure_ascii=False)
    removed_section = format_removed_lines_allowlist_section(removed_map)
    commit_msg = (target_manifest.get("commit_message") or "").strip()
    bug_ids = ", ".join(target_manifest.get("bug_ids") or []) or "None"
    repo_dir_arg: str | Path = "." if repo_dir is None else repo_dir
    enclosing_context = build_enclosing_file_context(
        target_manifest,
        repo_dir=repo_dir_arg,
    )
    enclosing_section = (
        f"## Enclosing File Context\n```text\n{enclosing_context}\n```\n\n"
        if enclosing_context
        not in ("", "(no changed files)", "(enclosing file context unavailable)")
        else ""
    )
    use_fast_model = is_incremental or risk_tier == "lite"
    commit_spec = resolve_manifest_commit_dialect(
        target_manifest,
        repo_dir=repo_dir_arg,
    )
    raw_reliability_diff = extract_manifest_diff_text(target_manifest)
    allowed_map = incremental_changed_lines(target_manifest)
    reliability_diff = (
        filter_unified_diff_to_lines(
            raw_reliability_diff,
            allowed_map,
            removed_lines_by_file=removed_map,
        )
        if allowed_map is not None
        else raw_reliability_diff
    )
    checks_by_specialist = match_reliability_checks_by_specialist(
        reliability_diff, commit_message=commit_msg
    )
    prompts: List[Dict[str, Any]] = []
    for spec in REVIEW_SWARM_SPECIALISTS:
        if (
            is_incremental
            and spec["name"] == COMMIT_AUDITOR_NAME
            and not msg_changed
            and not prior_map.get(COMMIT_AUDITOR_NAME)
        ):
            continue
        prior_section = build_prior_context_section(
            spec["name"], target_manifest, short_id_len=SHORT_ID_DISPLAY_LEN
        )
        focus_text = (
            f"{spec['focus']}\n\n{format_commit_auditor_guidance(commit_spec)}"
            if spec["name"] == COMMIT_AUDITOR_NAME
            else spec["focus"]
        )
        reliability_section = format_reliability_checks_section(
            checks_by_specialist.get(spec["name"], ())
        )
        prompt_text = (
            f"# Role: {spec['role']} (`{spec['name']}`)\n"
            f"Target: {target_manifest.get('target_type')} `{target_manifest.get('target_id')}` "
            f"(project `{target_manifest.get('project')}`, branch `{target_manifest.get('branch')}`)\n"
            f"Referenced Bug IDs: {bug_ids}\n\n"
            f"## Specialist Assignment (`{spec['workflow_mapping']}`)\n{focus_text}\n\n"
            f"{reliability_section}"
            f"{SHARED_SPECIALIST_RULES}\n{prior_section}"
            f"## Modified Line Allowlist (`changed_lines_by_file`)\n```json\n{changed_json}\n```\n\n"
            f"{removed_section}"
            f"## `/COMMIT_MSG`\n```text\n{commit_msg}\n```\n\n"
            f"{enclosing_section}"
            f"## Unified Diff\n```diff\n{diff_text}\n```\n"
        )
        prompts.append({
            "name": spec["name"],
            "role": spec["role"],
            "model": INCREMENTAL_PASS_MODEL if use_fast_model else spec["model"],
            "workflow_mapping": spec["workflow_mapping"],
            "prompt": prompt_text,
        })
    return prompts


def generate_run_workflow_script(
    manifest_path: Path,
    output_dir: Path,
    cache_root: Optional[Path] = None,
    verdict_filename: Optional[str] = None,
) -> str:
    """Generates a single-wave 8-agent `run_workflow` Python script with atomic output writes."""
    repo_src_dir = Path(__file__).resolve().parents[2]
    resolved_cache = cache_root if cache_root is not None else output_dir.parent
    resolved_verdict = (
        verdict_filename
        if verdict_filename is not None
        else resolve_expected_review_verdict_filename()
    )
    return WORKFLOW_SCRIPT_TEMPLATE.format(
        repo_src_dir=repr(str(repo_src_dir)),
        manifest_path=repr(str(manifest_path)),
        output_dir=repr(str(output_dir)),
        cache_root=repr(str(resolved_cache)),
        verdict_filename_expr=repr(resolved_verdict),
    )


def _resolve_target_manifest(
    cl: Optional[str],
    commit: Optional[str],
    target: Optional[str],
    repo_dir: Optional[Path],
    preloaded_target: Optional[Dict[str, Any]],
    branch_hint: Optional[str],
) -> Dict[str, Any]:
    """Resolves the target manifest dictionary from a preloaded dict, Gerrit CL, or Git commit."""
    if preloaded_target is not None:
        return dict(preloaded_target)
    if cl:
        return fetch_gerrit_cl_target(cl)
    if target:
        try:
            cl_id = parse_cl_identifier(target)
        except ValueError:
            commit = target
        else:
            return fetch_gerrit_cl_target(cl_id)
    return fetch_git_commit_target(
        commit or "HEAD",
        repo_dir=repo_dir,
        branch_hint=branch_hint,
    )


def _write_bundle_artifacts(
    base_out: Path,
    effective_root: Path,
    target_manifest: Dict[str, Any],
    specialists: List[Dict[str, Any]],
    *,
    verdict_filename: Optional[str] = None,
) -> Dict[str, str]:
    """Atomically writes `diff_manifest.json`, `run_review_swarm_workflow.py`, and `swarm_workers.json`."""
    manifest_path = base_out / "diff_manifest.json"
    workflow_script_path = base_out / "run_review_swarm_workflow.py"
    swarm_briefs_path = base_out / "swarm_workers.json"

    atomic_write_text(
        manifest_path,
        json.dumps(target_manifest, indent=2, ensure_ascii=False) + "\n",
    )
    atomic_write_text(
        workflow_script_path,
        generate_run_workflow_script(
            manifest_path,
            base_out,
            cache_root=effective_root,
            verdict_filename=verdict_filename,
        ),
    )
    swarm_workers = [
        {
            "name": spec["name"],
            "role": spec["role"],
            "model": spec["model"],
            "workflow_mapping": spec["workflow_mapping"],
            "brief": spec["prompt"],
        }
        for spec in specialists
    ]
    atomic_write_text(
        swarm_briefs_path,
        json.dumps(swarm_workers, indent=2, ensure_ascii=False) + "\n",
    )
    status_path = write_initial_swarm_status(base_out, target_manifest, specialists)
    return {
        "manifest_path": str(manifest_path),
        "workflow_script_path": str(workflow_script_path),
        "swarm_briefs_path": str(swarm_briefs_path),
        "swarm_status_path": str(status_path),
    }


def prepare_review_swarm_bundle(
    cl: Optional[str] = None,
    commit: Optional[str] = None,
    mode: str = "workflow",
    repo_dir: Optional[str | Path] = None,
    output_dir: Optional[Path] = None,
    cache_root: Optional[Path] = None,
    preloaded_target: Optional[Dict[str, Any]] = None,
    branch_hint: Optional[str] = None,
    target: Optional[str] = None,
    force_full: bool = False,
    actor_policy: Optional[ActorPolicy] = None,
) -> Dict[str, Any]:
    """Prepares the diff manifest, specialist prompts, and `run_workflow` script."""
    policy = actor_policy if actor_policy is not None else resolve_actor_policy()
    policy.validate_no_gate_bypass()
    verdict_filename = resolve_expected_review_verdict_filename(policy)
    explicit_repo = optional_repo_path(repo_dir)
    manifest_repo_arg = (
        expand_repo_path(explicit_repo, resolve=False)
        if explicit_repo is not None and preloaded_target is None
        else None
    )
    raw_manifest = _resolve_target_manifest(
        cl=cl,
        commit=commit,
        target=target,
        repo_dir=manifest_repo_arg,
        preloaded_target=preloaded_target,
        branch_hint=branch_hint,
    )
    target_id = str(raw_manifest.get("target_id") or "HEAD")
    safe_id = build_swarm_target_dir_name(
        target_id,
        target_type=raw_manifest.get("target_type"),
        current_revision=raw_manifest.get("current_revision"),
    )
    effective_root = cache_root if cache_root is not None else (get_harness_base_dir() / REVIEW_SWARM_SUBDIR)
    target_manifest = apply_incremental_history(raw_manifest, effective_root, force_full=force_full)
    manifest_repo = optional_repo_path(target_manifest.get("repo_dir"))
    is_remote_cl = target_manifest.get("target_type") == "gerrit_cl"
    anchored_repo = select_target_repo_path(
        manifest_repo, explicit_repo, isolate_cwd=is_remote_cl
    )
    stage_repo_dir: str | Path = (
        "." if anchored_repo is None else anchored_repo
    )
    if anchored_repo is not None:
        target_manifest["repo_dir"] = os.fspath(
            expand_repo_path(anchored_repo, resolve=True)
        )
    else:
        target_manifest.pop("repo_dir", None)
    tier_info = classify_review_risk_tier(
        target_manifest,
        repo_dir=stage_repo_dir,
        force_full=force_full,
    )
    target_manifest["risk_tier"] = tier_info["risk_tier"]
    target_manifest["code_files"] = tier_info["code_files"]
    target_manifest["code_lines_changed"] = tier_info["code_lines_changed"]
    base_out = output_dir if output_dir is not None else (effective_root / safe_id)
    base_out.mkdir(parents=True, exist_ok=True)

    specialists = build_specialist_prompts(target_manifest, repo_dir=stage_repo_dir)
    paths = _write_bundle_artifacts(
        base_out,
        effective_root,
        target_manifest,
        specialists,
        verdict_filename=verdict_filename,
    )
    if (
        tier_info["risk_tier"] in ("stage0_only", "stage0_blocked")
        and not (base_out / verdict_filename).is_file()
    ):
        stage0_outputs = tier_info["stage0_outputs"]
        stage0_metrics = build_wave_metrics(target_manifest, stage0_outputs, 0.01)
        aggregated = filter_and_aggregate_findings(
            stage0_outputs,
            target_manifest.get("changed_lines_by_file") or {},
            metrics=stage0_metrics,
            removed_lines_by_file=resolve_manifest_removed_lines(target_manifest),
        )
        write_review_swarm_verdict_artifacts(
            base_out,
            aggregated,
            verdict_filename=verdict_filename,
        )
        if target_manifest.get("review_scope") != "incremental":
            persist_iteration_and_metrics(
                base_out, effective_root, target_manifest, stage0_outputs, aggregated, stage0_metrics
            )
        status_doc = json.loads(Path(paths["swarm_status_path"]).read_text(encoding="utf-8"))
        write_completed_swarm_status(base_out, status_doc, aggregated, stage0_metrics)
    spec_meta = [{k: s[k] for k in ("name", "role", "model", "workflow_mapping")} for s in specialists]
    return {
        "mode": mode, "target_type": target_manifest.get("target_type"), "target_id": target_id,
        "change_key": target_manifest.get("change_key", ""),
        "round_number": target_manifest.get("round_number", 1),
        "review_scope": target_manifest.get("review_scope", "full"),
        "risk_tier": target_manifest["risk_tier"],
        "stage0_blocking_count": tier_info["stage0_blocking_count"],
        "code_lines_changed": target_manifest["code_lines_changed"],
        "subject": target_manifest.get("subject", ""), "bug_ids": target_manifest.get("bug_ids", []),
        "files": target_manifest.get("files", []),
        "changed_lines_by_file": target_manifest.get("changed_lines_by_file") or {},
        "removed_lines_by_file": target_manifest.get("removed_lines_by_file") or {},
        "specialist_count": len(specialists), "specialists": spec_meta,
        "verdict_filename": verdict_filename,
        **paths, "output_dir": str(base_out),
    }


__all__ = [
    "CODE_REVIEW_EXTENSIONS",
    "COMMIT_MSG_FILE",
    "DEFAULT_GERRIT_HOST",
    "LITE_SWARM_MAX_CODE_LINES",
    "MAX_SWARM_CONCURRENCY",
    "REVIEW_SWARM_SPECIALISTS",
    "REVIEW_SWARM_SUBDIR",
    "SHARED_SPECIALIST_RULES",
    "SPECIALIST_FINDING_ITEM_SCHEMA",
    "SPECIALIST_OUTPUT_SCHEMA",
    "VERIFIER_SCHEMA",
    "WORKFLOW_SCRIPT_TEMPLATE",
    "apply_verifier_decisions",
    "apply_verifier_to_specialist_outputs",
    "atomic_write_text",
    "build_enclosing_file_context",
    "build_gerrit_review_payload",
    "build_refutation_verifier_prompt",
    "build_specialist_prompts",
    "classify_review_risk_tier",
    "collect_blocking_candidates",
    "extract_bug_ids_from_commit_msg",
    "fetch_gerrit_cl_target",
    "fetch_git_commit_target",
    "filter_and_aggregate_findings",
    "format_commit_auditor_guidance",
    "generate_run_workflow_script",
    "normalize_stage1_outputs",
    "parse_cl_identifier",
    "parse_unified_diff_changed_lines",
    "prepare_review_swarm_bundle",
    "render_review_swarm_markdown",
    "resolve_git_repo_dir",
    "run_deterministic_stage0",
    "serialize_changed_lines",
]
