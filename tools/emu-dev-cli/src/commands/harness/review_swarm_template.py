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
"""Prompt formatting and `run_workflow` script template for `review_swarm.py`."""

from __future__ import annotations

from collections.abc import Mapping
import json
from types import MappingProxyType
from typing import Any

from lib.commit_dialect_inputs import (
    format_dialect_names,
    format_forbidden_colon_trailers,
    format_forbidden_eq_trailers,
)
from lib.commit_dialects import (
    ALLOWED_SEMANTIC_TYPES,
    CommitDialect,
    DIALECT_SPECS,
    DialectSpec,
    UNIVERSAL_FORBIDDEN_EQ_TRAILERS,
)

_BRACKET_TAG_LABELS: Mapping[CommitDialect, str] = MappingProxyType({
    CommitDialect.STUDIO_BRACKET: "Feature",
    CommitDialect.ANDROID_PLATFORM: "Subsystem",
})
_FORBIDDEN_EQ_TRAILERS_TEXT: str = format_forbidden_eq_trailers()
_STUDIO_FORBIDDEN_COLON: str = format_forbidden_colon_trailers(
    DIALECT_SPECS[CommitDialect.STUDIO_BRACKET].forbidden_colon_trailers
)
_STUDIO_FORBIDDEN_COLON_CLAUSE: str = (
    f" with no {_STUDIO_FORBIDDEN_COLON}" if _STUDIO_FORBIDDEN_COLON else ""
)
_DIALECT_FOCUS_SUMMARY: str = (
    f"`{CommitDialect.AEMU_SEMANTIC.value}` "
    f"<={DIALECT_SPECS[CommitDialect.AEMU_SEMANTIC].max_subject_len} chars, "
    f"`{CommitDialect.STUDIO_BRACKET.value}` "
    f"`[{_BRACKET_TAG_LABELS[CommitDialect.STUDIO_BRACKET]}] Summary` "
    f"<={DIALECT_SPECS[CommitDialect.STUDIO_BRACKET].max_subject_len} chars"
    f"{_STUDIO_FORBIDDEN_COLON_CLAUSE}, "
    f"`{CommitDialect.ANDROID_PLATFORM.value}` "
    f"`[{_BRACKET_TAG_LABELS[CommitDialect.ANDROID_PLATFORM]}] Summary` "
    "with no `go/xr-banned-word` codenames, or "
    f"`{CommitDialect.GENERIC.value}` freeform "
    f"(all dialects: {format_dialect_names(backticks=True)})"
)
COMMIT_AUDITOR_FOCUS: str = (
    "Audit `/COMMIT_MSG` using `aemu_validate_commit_message` against the repository's "
    f"resolved commit dialect (`lib.commit_dialects`: {_DIALECT_FOCUS_SUMMARY}). "
    f"Reject forbidden agent trailers ({_FORBIDDEN_EQ_TRAILERS_TEXT}). "
    "Cross-check the referenced `Bug:` ID in Buganizer to verify the "
    'issue exists and matches the diff. Report findings on `file: "/COMMIT_MSG"`.'
)


def format_commit_auditor_guidance(spec: DialectSpec) -> str:
    """Formats dialect-specific guidance appended to `COMMIT_AUDITOR_FOCUS`.

    Universal forbidden `KEY=` trailers are listed once in
    `COMMIT_AUDITOR_FOCUS`; this helper adds only extra `spec.forbidden_trailers`
    beyond `UNIVERSAL_FORBIDDEN_EQ_TRAILERS`.
    """
    if spec.subject_format == "semantic":
        allowed = tuple(t.strip() for t in spec.allowed_types if t.strip())
        types = "|".join(allowed or ALLOWED_SEMANTIC_TYPES)
        fmt = f"`<type>[optional scope]: <Description>` (allowed types: {types})"
    elif spec.subject_format == "bracket":
        tag = _BRACKET_TAG_LABELS.get(spec.dialect, "Feature")
        fmt = f"`[{tag}] <Summary>`"
    else:
        fmt = "freeform summary line"
    extras: list[str] = []
    optional_parts: list[str] = []
    if not spec.require_body:
        optional_parts.append("body")
    if not spec.require_bug_footer:
        optional_parts.append("`Bug:`")
    if not spec.require_test_footer:
        optional_parts.append("`Test:`")
    if optional_parts:
        extras.append(f"optional {' / '.join(optional_parts)}")
    if not spec.require_capitalized_description:
        extras.append("leading capitalization optional")
    if spec.forbidden_colon_trailers:
        cols = format_forbidden_colon_trailers(spec.forbidden_colon_trailers)
        if cols:
            extras.append(f"forbid {cols} trailer(s)")
    if spec.check_banned_codenames:
        extras.append(
            "reject confidential hardware codenames (go/xr-banned-word)"
        )
    tail = f"; {'; '.join(extras)}" if extras else ""
    extra_eq = set(spec.forbidden_trailers) - set(
        UNIVERSAL_FORBIDDEN_EQ_TRAILERS
    )
    extra_eq_text = format_forbidden_eq_trailers(extra_eq) if extra_eq else ""
    trailer_note = (
        f" Also reject {extra_eq_text} trailers." if extra_eq_text else ""
    )
    return (
        f"Active commit dialect: `{spec.dialect.value}` ({spec.display_name}). "
        f"Call `aemu_validate_commit_message` with `dialect=\"{spec.dialect.value}\"`. "
        f"Subject format: {fmt}; preferred <= {spec.preferred_subject_len} chars "
        f"(hard max {spec.max_subject_len}); body wrap <= {spec.max_line_len} "
        f"chars{tail}.{trailer_note}"
    )


SHARED_SPECIALIST_RULES: str = """## Shared Non-Negotiable Review Rules
1. **Strict Diff Boundary**: Only report findings on added or modified lines in the diff (`changed_lines_by_file`) or removed parent-image lines (`removed_lines_by_file`, when present for deleted code/files). NEVER report findings on untouched surrounding code, pre-existing issues, or unmodified callers.
2. **High Signal Only (Zero Pedantry)**: Skip trivial nitpicks, style preferences not backed by team rules, or theoretical lectures (`sin^2(a) + cos^2(a) = 1`). Return an empty `findings: []` array if your specialist area is clean.
3. **Concise & Actionable**: Keep each finding's `message` to 1-3 sentences identifying the concrete defect or rule violation and provide a drop-in `suggested_fix`.
4. **Explicit Severity Rubric (Only `blocking` Blocks Gerrit Upload)**:
   - `"blocking"` (Severe — blocks upload): ONLY for verified functional bugs, thread-safety/lock/lifetime races, resource/FD/memory leaks, unguarded null/bounds/StatusOr dereferences, wrong API contracts/state transitions, cross-platform/Unicode breakages (`std::ifstream`/`fopen` on paths, missing `cc_binary_with_manifest`), or broken `BUILD.bazel` targets.
   - `"warning"` (Medium — non-blocking advisory): library reuse opportunities, error-message wording (`go/error-messages`), StatusOr naming (`TotW 181`), modularity/control-flow refactoring, named constants, or commit-message formatting.
   - `"nit"` (Low — non-blocking minor suggestion): minor readability or documentation polish.
5. **Verify Against Enclosing File Context**: Before reporting a missing lock, missing null/bounds check, or missing header/declaration, inspect the `Enclosing File Context` section (when present) to verify it is not already handled just outside the diff hunk.
"""


def build_prior_context_section(
    spec_name: str,
    target_manifest: Mapping[str, Any],
    *,
    short_id_len: int = 12,
) -> str:
    """Formats incremental-pass prior specialist feedback when `review_scope == 'incremental'`."""
    if target_manifest.get("review_scope") != "incremental":
        return ""
    round_num = int(target_manifest.get("round_number") or 2)
    prev_short = str(target_manifest.get("previous_target_id") or "")[:short_id_len]
    prior_items = (target_manifest.get("prior_specialist_feedback") or {}).get(spec_name) or []
    prior_json = json.dumps(prior_items, indent=2, ensure_ascii=False)
    return (
        f"## Incremental Review Context (Round {round_num}, Interdiff from `{prev_short}`)\n"
        "Verify whether your previous pass findings below were resolved, inspect only the "
        "interdiff hunks below for new defects on `changed_lines_by_file` or "
        "`removed_lines_by_file`, and return `findings: []` if clean.\n\n"
        "### Previous Pass Feedback From Your Specialist Role\n"
        f"```json\n{prior_json}\n```\n\n"
    )


def format_removed_lines_allowlist_section(
    removed_map: Mapping[str, Any] | None,
) -> str:
    """Formats the optional `removed_lines_by_file` prompt allowlist section."""
    if not removed_map:
        return ""
    removed_json = json.dumps(removed_map, indent=2, ensure_ascii=False)
    return (
        "## Removed Parent-Image Line Allowlist (`removed_lines_by_file`, `side: \"PARENT\"`)\n"
        f"```json\n{removed_json}\n```\n\n"
    )

WORKFLOW_SCRIPT_TEMPLATE: str = '''# Auto-generated 8-Specialist Single-Wave Parallel Code-Review Workflow
import json
from pathlib import Path
import sys
import time

REPO_SRC_DIR = {repo_src_dir}
if REPO_SRC_DIR not in sys.path:
    sys.path.insert(0, REPO_SRC_DIR)

from commands.harness.review_gate_schema import build_verifier_schema
from commands.harness.review_swarm_cli import (
    apply_manifest_stage2_verification,
    finalize_swarm_wave,
    prepare_stage2_candidates,
)
from commands.harness.review_swarm_status import (
    DIFF_MANIFEST_FILENAME,
    record_specialist_completion,
    write_auditing_swarm_status,
)
from commands.harness.review_swarm import (
    MAX_SWARM_CONCURRENCY,
    SPECIALIST_OUTPUT_SCHEMA,
    build_enclosing_file_context,
    build_refutation_verifier_prompt,
    build_specialist_prompts,
    filter_and_aggregate_findings,
    run_deterministic_stage0,
)
from lib.output import ensure_utf8_stdio

try:
    from advanced import parallel as _adv_parallel
except ImportError:
    _adv_parallel = None

_REQUIRED_WORKFLOW_ARGS = ("manifest_path", "output_dir", "cache_root")
_invalid_args = [
    key
    for key in _REQUIRED_WORKFLOW_ARGS
    if not isinstance(args.get(key), str) or not args[key].strip()
]
if _invalid_args:
    _received_keys = sorted(str(key) for key in args.keys())
    raise ValueError(
        "Failed to start review-swarm workflow: missing or invalid "
        "run_workflow Args keys: "
        + ", ".join(_invalid_args)
        + " (expected non-empty path strings for "
        + ", ".join(_REQUIRED_WORKFLOW_ARGS)
        + "; received keys: "
        + repr(_received_keys)
        + "). Pass the `workflow_args` dict returned by "
        "`aemu_prepare_review_swarm` (or `emu-dev-cli harness review-swarm`)."
    )
EXPECTED_CACHE_ROOT = Path({expected_cache_root})
MANIFEST_PATH = Path(args["manifest_path"])
OUTPUT_DIR = Path(args["output_dir"])
CACHE_ROOT = Path(args["cache_root"])
_expected_manifest = (OUTPUT_DIR / DIFF_MANIFEST_FILENAME).resolve(strict=False)
if MANIFEST_PATH.resolve(strict=False) != _expected_manifest:
    raise ValueError(
        "Failed to start review-swarm workflow: mismatched run_workflow Args: "
        f"manifest_path={{str(MANIFEST_PATH)!r}} does not match "
        f"output_dir={{str(OUTPUT_DIR)!r}} (expected "
        f"{{str(_expected_manifest)!r}}). Pass the matching `workflow_args` "
        "dict returned by `aemu_prepare_review_swarm` (or "
        "`emu-dev-cli harness review-swarm`) without mixing paths across "
        "targets."
    )
_expected_cache_root = EXPECTED_CACHE_ROOT.resolve(strict=False)
if CACHE_ROOT.resolve(strict=False) != _expected_cache_root:
    raise ValueError(
        "Failed to start review-swarm workflow: mismatched run_workflow Args: "
        f"cache_root={{str(CACHE_ROOT)!r}} does not match this script's "
        f"cache root {{str(_expected_cache_root)!r}}. Use the "
        "`workflow_script_path` and `workflow_args` returned together by "
        "`aemu_prepare_review_swarm` (or `emu-dev-cli harness review-swarm`)."
    )

manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
specialists = build_specialist_prompts(manifest)
wave_t0 = time.monotonic()
status_doc = write_auditing_swarm_status(OUTPUT_DIR, manifest, specialists)

phase("Stage 0: Deterministic Pre-Upload Checks")
# Local git_commit manifests auto-open GitBlobCommitFileProvider for ratchets.
stage0_outputs = run_deterministic_stage0(manifest)

phase("Wave 1: 8-Specialist Parallel Code Review")
log(
    f"Launching {{len(specialists)}} specialist(s) "
    f"(round={{manifest.get('round_number', 1)}}, scope={{manifest.get('review_scope', 'full')}})..."
)

async def _launch_specialist(spec):
    t0 = time.monotonic()
    effective_model = spec["model"]
    try:
        res = await agent(
            prompt=spec["prompt"],
            schema=SPECIALIST_OUTPUT_SCHEMA,
            role=spec["role"],
            model=effective_model,
        )
    except Exception:
        if effective_model != "flash":
            effective_model = "flash"
            res = await agent(
                prompt=spec["prompt"],
                schema=SPECIALIST_OUTPUT_SCHEMA,
                role=spec["role"],
                model=effective_model,
            )
        else:
            res = {{"findings": []}}
    elapsed = round(time.monotonic() - t0, 3)
    out = dict(res) if isinstance(res, dict) else {{"findings": []}}
    out["specialist"] = spec["name"]
    out["role"] = spec["role"]
    out["model"] = effective_model
    out["duration_sec"] = elapsed
    record_specialist_completion(OUTPUT_DIR, status_doc, out)
    log(f"[{{spec['name']}}] completed in {{elapsed:.2f}}s (model={{effective_model}})")
    return out

if not specialists:
    log("Incremental pass has 0 changed diff lines and 0 unresolved findings; skipping launches.")
    raw_results = []
elif _adv_parallel is not None:
    raw_results = await _adv_parallel(
        specialists,
        _launch_specialist,
        max_concurrency=MAX_SWARM_CONCURRENCY,
    )
else:
    raw_results = await parallel(specialists, _launch_specialist)

normalized_outputs, blocking_candidates, removed_lines_map = prepare_stage2_candidates(
    manifest, stage0_outputs, list(raw_results)
)
stage2_counts = {{}}
if blocking_candidates:
    phase("Stage 2: Refutation Verifier on Candidate Blocking Findings")
    enclosing_ctx = build_enclosing_file_context(manifest)
    v_prompt = build_refutation_verifier_prompt(manifest, blocking_candidates, enclosing_ctx)
    try:
        v_res = await agent(
            prompt=v_prompt,
            schema=build_verifier_schema(),
            role="Stage 2 Refutation Verifier",
            model="flash",
        )
    except Exception as exc:
        log(
            f"Stage 2 verifier failed ({{exc!r}}); keeping "
            f"{{len(blocking_candidates)}} candidate(s) blocking."
        )
        v_res = {{"decisions": []}}
    verified_outputs, stage2_counts = apply_manifest_stage2_verification(
        manifest,
        normalized_outputs,
        v_res,
        indexed_candidates=blocking_candidates,
    )
else:
    verified_outputs = normalized_outputs

wall_clock_sec = time.monotonic() - wave_t0
phase("Wave 2: Deterministic Python Diff-Boundary Filter & Telemetry Persistence")
aggregated = filter_and_aggregate_findings(
    verified_outputs,
    manifest.get("changed_lines_by_file") or {{}},
    removed_lines_by_file=removed_lines_map,
    render_markdown=False,
)
report_md_path, _, metrics_path, _ = finalize_swarm_wave(
    OUTPUT_DIR,
    CACHE_ROOT,
    manifest,
    status_doc,
    stage0_outputs,
    list(raw_results),
    normalized_outputs,
    aggregated,
    stage2_counts,
    wall_clock_sec,
    verdict_filename={verdict_filename_expr},
)

log(aggregated["reuse_audit_line"])
log(aggregated["error_audit_line"])
log(f"Saved report={{report_md_path}}, metrics={{metrics_path}} ({{wall_clock_sec:.2f}}s)")
ensure_utf8_stdio()
print(aggregated["markdown_report"])
'''

__all__ = [
    "COMMIT_AUDITOR_FOCUS",
    "SHARED_SPECIALIST_RULES",
    "WORKFLOW_SCRIPT_TEMPLATE",
    "build_prior_context_section",
    "format_commit_auditor_guidance",
    "format_removed_lines_allowlist_section",
]
