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
"""Pre-upload review-swarm gate evaluation and repository path resolution."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
from typing import Optional, Tuple

from commands.harness.constants import REPO_UPLOAD_VALUE_FLAGS
from commands.harness.review_swarm import (
    prepare_review_swarm_bundle,
    resolve_git_repo_dir,
)
from commands.harness.upload_command_paths import (
    extract_emu_repo_arg,
    first_regex_group,
    resolve_command_cwd,
    resolve_command_repo_dir,
    try_resolve_relative_path,
)
from commands.harness.upload_range_resolver import (
    RepoProjectTarget,
    ResolvedUploadRange,
    UploadRangeResolutionError,
    resolve_git_push_ranges,
    resolve_repo_upload_ranges,
    resolve_upload_commit_ranges,
)
from commands.harness.upload_review_payload import verify_cached_review_payload
from commands.harness.upload_segment_checks import (
    PRE_UPLOAD_GATE_PREFIX,
    check_global_segment_security,
    track_windows_cd_shadow,
    validate_upload_segment,
)
from commands.harness.upload_sibling_policy import (
    DEFAULT_SIBLING_POLICY,
    SiblingSegmentSafetyPolicy,
    UploadSegmentKind,
    classify_upload_segment,
    strip_emu_cli_globals,
)
from core.actor_policy import (
    ActorPolicy,
    StateGateMode,
    find_blocked_gate_bypasses,
    resolve_actor_policy,
)
from core.shell_segments import (
    ScannedShellSegment,
    iter_normalized_shell_segments,
)
from lib.git_ref_snapshot import GitRefSnapshotError, RepoManifestError

_BYPASS_OK_MSG = ("Allowed Gerrit upload (pre-upload review-swarm bypassed via "
                  "--skip-review-swarm / AEMU_SKIP_REVIEW_SWARM=1)")


def _format_chained_mutation_error(
    sibling_text: str,
    upload_text: str,
    detail: str,
) -> str:
    """Formats PreToolUse error when an unsafe sibling is chained with upload."""
    return (
        f"{PRE_UPLOAD_GATE_PREFIX}:\n"
        "  Cannot chain a HEAD-mutating command with a Gerrit upload in the "
        "same shell command.\n"
        f"  Reason: {detail}\n"
        f"  Run '{sibling_text}' in a separate command first, audit HEAD "
        "via `aemu_prepare_review_swarm(target=\"HEAD\")`, and then run "
        f"'{upload_text}' on its own.")


def _resolve_wrapper_repo_dir(seg: ScannedShellSegment, eff_cwd: str) -> Path:
    """Resolves Git repo dir for `emu-dev-cli` or `mise` upload commands."""
    base = Path(eff_cwd).resolve(strict=False)
    rem, _ = strip_emu_cli_globals(seg.argv[1:])
    repo_arg = extract_emu_repo_arg(rem)
    if repo_arg is not None:
        resolved = try_resolve_relative_path(repo_arg, base)
        if resolved is None:
            raise ValueError(f"Invalid '--repo' path {repo_arg!r}.")
        return resolve_git_repo_dir(repo_dir=resolved)
    return resolve_git_repo_dir(repo_dir=base)


def _audit_upload_targets(
    targets: Sequence[tuple[Path, str]],
    cache_root: Optional[Path],
    branch_hint: Optional[str],
    eff_cwd: str,
    allow_findings: bool,
    policy: ActorPolicy,
) -> Tuple[bool, str]:
    """Prepares & verifies review-swarm bundles sequentially per target."""
    last_ok = ""
    for repo_dir, commit_rev in targets:
        try:
            bundle = prepare_review_swarm_bundle(
                commit=commit_rev,
                repo_dir=repo_dir,
                cache_root=cache_root,
                branch_hint=branch_hint,
                actor_policy=policy,
            )
        except Exception as exc:
            return (
                False,
                f"{PRE_UPLOAD_GATE_PREFIX}: Could not inspect commit "
                f"'{commit_rev}' in '{repo_dir}' (cwd '{eff_cwd}'): "
                f"{type(exc).__name__}: {exc}. "
                f'Call `aemu_prepare_review_swarm(target="{commit_rev}", '
                f'repo_dir="{repo_dir}")` and execute '
                "`run_workflow(ScriptPath=..., Args=...)` before uploading.",
            )
        allowed, msg = verify_cached_review_payload(
            bundle,
            repo_dir,
            allow_findings=allow_findings,
            actor_policy=policy)
        if not allowed:
            return (False, msg)
        last_ok = msg
    if len(targets) > 1:
        return (
            True,
            f"Verified review-swarm audits for {len(targets)} target commits.",
        )
    return (True, last_ok)


def _unique_range_tips(
    ranges: Sequence[ResolvedUploadRange],) -> list[tuple[Path, str]]:
    """Deduplicates `(repo_root, tip_sha)` targets in encounter order.

    TODO(corakwue): Replace interim tip-only audit scope with full
    `base_sha..tip_sha` stack receipt verification via
    `upload_gate.verify_stack_upload_receipts` in CL 6d-2b.
    """
    seen: set[tuple[Path, str]] = set()
    tips: list[tuple[Path, str]] = []
    for rng in ranges:
        key = (rng.repo_root.resolve(strict=False), rng.tip_sha)
        if key not in seen:
            seen.add(key)
            tips.append((rng.repo_root, rng.tip_sha))
    return tips


def _merged_env(seg_env: Mapping[str, str]) -> dict[str, str]:
    merged = dict(os.environ)
    for k, v in seg_env.items():
        merged[k] = v
    return merged


def _resolve_upload_segment_targets(
    seg: ScannedShellSegment,
    kind: UploadSegmentKind,
    eff_cwd: str,
    cwd_tainted: bool,
    policy: ActorPolicy,
    *,
    skip_requested: bool,
) -> tuple[Optional[Tuple[bool, str]], list[tuple[Path, str]], Optional[str]]:
    """Resolves `(early_verdict, targets, branch_hint)` for one upload seg."""
    if kind in (UploadSegmentKind.GIT_PUSH, UploadSegmentKind.REPO_UPLOAD):
        try:
            ranges = resolve_upload_commit_ranges(
                seg,
                base_cwd=eff_cwd,
                actor_policy=policy,
                allow_resolved_cwd_taint=(not cwd_tainted),
            )
        except (
                UploadRangeResolutionError,
                GitRefSnapshotError,
                RepoManifestError,
        ) as exc:
            return ((False, f"{PRE_UPLOAD_GATE_PREFIX}: {exc.format_human()}"),
                    [], None)
        except Exception as exc:
            return (
                (
                    False,
                    f"{PRE_UPLOAD_GATE_PREFIX}: Unexpected error resolving "
                    f"upload target from '{eff_cwd}' "
                    f"({type(exc).__name__}: {exc}). Verify the repository "
                    "path and retry.",
                ),
                [],
                None,
            )
        if kind == UploadSegmentKind.GIT_PUSH and not ranges:
            return (
                (
                    False,
                    f"{PRE_UPLOAD_GATE_PREFIX}: Refused 'git push' with no "
                    f"resolvable push ranges ({seg.raw_text.strip()!r}). "
                    "Pass an explicit '<src>:refs/for/<branch>' refspec or "
                    "configure 'remote.<name>.push'.",
                ),
                [],
                None,
            )
        if skip_requested:
            return ((True, _BYPASS_OK_MSG), [], None)
        if kind == UploadSegmentKind.REPO_UPLOAD and not ranges:
            return (
                (
                    True,
                    "Verified repo upload target(s): 0 unuploaded local "
                    "commits ahead of remote target.",
                ),
                [],
                None,
            )
        pr = seg.parsed_repo
        hint = (None if (pr is None or pr.is_current_branch) else
                pr.branch_override)
        return (None, _unique_range_tips(ranges), hint)

    if skip_requested:
        return ((True, _BYPASS_OK_MSG), [], None)
    try:
        targets = [(_resolve_wrapper_repo_dir(seg, eff_cwd), "HEAD")]
    except Exception as exc:
        return (
            (
                False,
                f"{PRE_UPLOAD_GATE_PREFIX}: Could not resolve target Git "
                f"repository from '{eff_cwd}' ({type(exc).__name__}: {exc}). "
                "Pass a valid '--repo <git-repo-path>' or run from inside a "
                "Git checkout.",
            ),
            [],
            None,
        )
    return (None, targets, None)


def _evaluate_single_upload_segment(
    seg: ScannedShellSegment,
    kind: UploadSegmentKind,
    eff_cwd: str,
    cwd_tainted: bool,
    policy: ActorPolicy,
    cache_root: Optional[Path],
) -> Tuple[bool, str]:
    """Evaluates bypass rules, argv/range resolution, and review-swarm audit."""
    env_map = _merged_env(seg.env_overrides)
    has_skip_flag = "--skip-review-swarm" in seg.argv[1:]
    if policy.state_gate_mode == StateGateMode.ENFORCE:
        blocked = find_blocked_gate_bypasses(
            policy,
            env=env_map,
            skip_review_swarm=has_skip_flag,
            cli_args=seg.argv[1:],
        )
        if blocked:
            return (
                False,
                f"{PRE_UPLOAD_GATE_PREFIX}: Review-swarm bypass "
                f"({', '.join(blocked)}) is prohibited under ENFORCE "
                "state-gate mode.",
            )

    arg_err = validate_upload_segment(seg,
                                      kind,
                                      cwd_tainted,
                                      policy,
                                      allow_implicit_zero_refspec=True)
    if arg_err is not None:
        return (False, arg_err)

    skip_requested = has_skip_flag or (
        env_map.get("AEMU_SKIP_REVIEW_SWARM") == "1")
    allow_findings = (env_map.get("AEMU_ALLOW_REVIEW_FINDINGS") == "1" and
                      policy.state_gate_mode != StateGateMode.ENFORCE)

    early, targets, hint = _resolve_upload_segment_targets(
        seg,
        kind,
        eff_cwd,
        cwd_tainted,
        policy,
        skip_requested=skip_requested,
    )
    if early is not None:
        return early
    return _audit_upload_targets(targets, cache_root, hint, eff_cwd,
                                 allow_findings, policy)


def evaluate_upload_command(
    command: str,
    review_swarm_cache_root: Optional[Path] = None,
    default_cwd: Optional[Path] = None,
    *,
    actor_policy: Optional[ActorPolicy] = None,
    segments: Optional[Sequence[ScannedShellSegment]] = None,
) -> Optional[Tuple[bool, str]]:
    """Gates Gerrit uploads on closed argv/sibling/push-option/swarm rules."""
    if not command:
        return None
    policy = (actor_policy
              if actor_policy is not None else resolve_actor_policy())
    try:
        base_dir = (default_cwd or Path.cwd()).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        base_dir = default_cwd or Path(".")
    segs = (tuple(segments) if segments is not None else tuple(
        iter_normalized_shell_segments(command, initial_cwd=str(base_dir))))
    if not segs:
        return None

    cwd_states = track_windows_cd_shadow(segs, str(base_dir))
    uploads: list[tuple[int, ScannedShellSegment, UploadSegmentKind]] = []
    siblings: list[ScannedShellSegment] = []

    for idx, seg in enumerate(segs):
        err = check_global_segment_security(seg, policy)
        if err is not None:
            return (False, err)
        kind = classify_upload_segment(seg)
        if kind is not None:
            uploads.append((idx, seg, kind))
        else:
            siblings.append(seg)

    if not uploads:
        return None

    first_upload_txt = uploads[0][1].raw_text.strip()
    for sib in siblings:
        ok, detail = DEFAULT_SIBLING_POLICY.check_sibling(sib)
        if not ok:
            return (
                False,
                _format_chained_mutation_error(sib.raw_text.strip(),
                                               first_upload_txt, detail),
            )

    last_ok_msg = ""
    for idx, seg, kind in uploads:
        eff_cwd, cwd_tainted = cwd_states[idx]
        ok, msg = _evaluate_single_upload_segment(
            seg,
            kind,
            eff_cwd,
            cwd_tainted,
            policy,
            review_swarm_cache_root,
        )
        if not ok:
            return (False, msg)
        last_ok_msg = msg

    return (True, last_ok_msg)


__all__ = [
    "DEFAULT_SIBLING_POLICY",
    "REPO_UPLOAD_VALUE_FLAGS",
    "RepoProjectTarget",
    "ResolvedUploadRange",
    "SiblingSegmentSafetyPolicy",
    "UploadRangeResolutionError",
    "evaluate_upload_command",
    "first_regex_group",
    "resolve_command_cwd",
    "resolve_command_repo_dir",
    "resolve_git_push_ranges",
    "resolve_repo_upload_ranges",
    "resolve_upload_commit_ranges",
]
