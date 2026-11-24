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
import json
import os
from pathlib import Path
import re
import shlex
from typing import Any, Dict, Optional, Tuple

from commands.harness.constants import (
    GIT_C_FLAG_PATTERN,
    REPO_DIR_CD_PATTERN,
    REPO_FLAG_PATTERN,
    REPO_UPLOAD_BRANCH_FLAG_PATTERN,
    REPO_UPLOAD_TAIL_PATTERN,
)
from commands.harness.review_swarm import (
    prepare_review_swarm_bundle,
    resolve_git_repo_dir,
)
from commands.harness.review_targets import _probe_git_toplevel
from commands.harness.upload_segment_checks import (
    PRE_UPLOAD_GATE_PREFIX,
    check_global_segment_security,
    extract_emu_repo_arg,
    git_segment_has_explicit_abs_repo,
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
from core.git_argv import parse_git_argv
from core.shell_segments import (
    ScannedShellSegment,
    iter_normalized_shell_segments,
)

_PRE_UPLOAD_GATE_PREFIX = PRE_UPLOAD_GATE_PREFIX

REPO_UPLOAD_VALUE_FLAGS = frozenset(
    "-j --jobs --topic --hashtag --ht -l --label --pd "
    "--patchset-description --re --reviewers --cc --br --branch "
    "-o --push-option -D --destination --dest".split())


def first_regex_group(match: Optional[re.Match[str]]) -> Optional[str]:
    """Returns the first non-empty captured group from a regex match."""
    if not match:
        return None
    for group_val in match.groups():
        if group_val:
            return group_val
    return None


def _resolve_relative_to_base(raw_path: str, base_dir: Path) -> Path:
    """Resolves `raw_path` relative to `base_dir` unless absolute."""
    expanded = Path(raw_path).expanduser()
    return (expanded.resolve() if expanded.is_absolute() else
            (base_dir / expanded).resolve())


def _extract_repo_upload_positional_dir(command: str,
                                        base_dir: Path) -> Optional[Path]:
    """Extracts positional `<project>` dir from `repo upload [opts] <proj>`."""
    tail_match = REPO_UPLOAD_TAIL_PATTERN.search(command)
    if not tail_match:
        return None
    try:
        tokens = [
            tok.strip("\"'")
            for tok in shlex.split(tail_match.group(1), posix=(os.name != "nt"))
        ]
    except ValueError:
        tokens = tail_match.group(1).split()
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok in REPO_UPLOAD_VALUE_FLAGS:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        resolved = _resolve_relative_to_base(tok, base_dir)
        if resolved.is_dir():
            return resolved
    return None


def resolve_command_cwd(
    command: str,
    git_c_text: str = "",
    default_cwd: Optional[Path] = None,
) -> Path:
    """Returns cwd after a leading `cd <dir>` and `git -C <dir>`."""
    try:
        base_dir = (default_cwd or Path.cwd()).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        base_dir = default_cwd or Path(".")
    for raw_dir in (
            first_regex_group(REPO_DIR_CD_PATTERN.search(command)),
            first_regex_group(GIT_C_FLAG_PATTERN.search(git_c_text)),
    ):
        if raw_dir:
            base_dir = _resolve_relative_to_base(raw_dir, base_dir)
    return base_dir


def resolve_command_repo_dir(command: str,
                             default_cwd: Optional[Path] = None) -> Path:
    """Resolves the Git repo targeted by a `git commit` or upload command."""
    branch_hint = first_regex_group(
        REPO_UPLOAD_BRANCH_FLAG_PATTERN.search(command))
    current_base = resolve_command_cwd(command, default_cwd=default_cwd)
    for pattern in (REPO_FLAG_PATTERN, GIT_C_FLAG_PATTERN):
        raw_dir = first_regex_group(pattern.search(command))
        if raw_dir:
            candidate = _resolve_relative_to_base(raw_dir, current_base)
            return resolve_git_repo_dir(repo_dir=candidate,
                                        branch_hint=branch_hint)
    positional_dir = _extract_repo_upload_positional_dir(command, current_base)
    return resolve_git_repo_dir(
        repo_dir=positional_dir or current_base,
        branch_hint=branch_hint,
    )


def _read_review_payload_finding_count(
    payload_path: Path,
    target_id: str,
    script_path: str,
) -> Tuple[Optional[int], Optional[str]]:
    """Reads unresolved finding count, failing closed on invalid JSON."""
    try:
        review_payload = json.loads(payload_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return (
            None,
            f"{_PRE_UPLOAD_GATE_PREFIX}: Failed to read or parse "
            f"review-swarm payload '{payload_path}' for commit '{target_id}' "
            f"({exc}). Wait for `run_workflow(ScriptPath=\"{script_path}\")` "
            "to complete or re-run it before uploading.",
        )
    if not isinstance(review_payload, dict):
        return (
            None,
            f"{_PRE_UPLOAD_GATE_PREFIX}: Invalid review-swarm payload format "
            f"in '{payload_path}' for commit '{target_id}' (expected a JSON "
            f"object, got {type(review_payload).__name__}).",
        )
    comments_map = review_payload.get("comments")
    if comments_map is None:
        return 0, None
    bad_comments = (type(comments_map).__name__
                    if not isinstance(comments_map, dict) else next(
                        (f"key '{k}' with value type {type(v).__name__}"
                         for k, v in comments_map.items()
                         if not isinstance(v, list)), None))
    if bad_comments is not None:
        return (
            None,
            f"{_PRE_UPLOAD_GATE_PREFIX}: Invalid 'comments' field in "
            f"'{payload_path}' for commit '{target_id}' (got {bad_comments}).",
        )
    blocking_count = 0
    for items in comments_map.values():
        for item in items:
            if not isinstance(item, dict):
                blocking_count += 1
                continue
            raw_sev = str(
                item.get("severity") or ("blocking" if item.get(
                    "unresolved", True) else "warning")).strip().lower()
            if raw_sev == "blocking":
                blocking_count += 1
    return blocking_count, None


def _verify_cached_review_payload(
    bundle: Dict[str, Any],
    repo_dir: Path,
    *,
    allow_findings: bool,
) -> Tuple[bool, str]:
    """Evaluates review-swarm payload status for a prepared commit bundle."""
    out_dir = Path(bundle["output_dir"])
    payload_path = out_dir / "gerrit_review_payload.json"
    script_path = bundle["workflow_script_path"]
    target_id = bundle["target_id"]
    subject = bundle.get("subject") or ""
    if not payload_path.is_file():
        return (
            False,
            f"{_PRE_UPLOAD_GATE_PREFIX}:\n"
            f"  Local commit '{target_id}' ({subject}) in '{repo_dir}' has not "
            "been audited by the 8-Specialist Parallel Code-Review Swarm "
            "before uploading to Gerrit.\n"
            f"  Auto-prepared 8-specialist review-swarm bundle at: "
            f"{script_path}\n"
            f"Next step: Execute `run_workflow(ScriptPath=\"{script_path}\")` "
            "(or `aemu_prepare_review_swarm`), fix and amend any findings on "
            "HEAD, and re-run the upload command.",
        )
    finding_count, parse_err = _read_review_payload_finding_count(
        payload_path, target_id, script_path)
    if parse_err is not None:
        return False, parse_err
    if (finding_count or 0) > 0 and not allow_findings:
        report_path = out_dir / "review_swarm_report.md"
        return (
            False,
            f"{_PRE_UPLOAD_GATE_PREFIX}:\n"
            f"  Local commit '{target_id}' ({subject}) has {finding_count} "
            f"unresolved review-swarm finding(s) in {report_path}.\n"
            "Next step: Address the findings, amend the commit, re-run the "
            "review-swarm on the amended HEAD commit, or set "
            "`AEMU_ALLOW_REVIEW_FINDINGS=1` under ADVISORY mode.",
        )
    return (
        True,
        f"Verified 8-Specialist Parallel Code-Review Swarm audit for HEAD "
        f"commit '{target_id}' (0 blocking findings)",
    )


def _format_chained_mutation_error(
    sibling_text: str,
    upload_text: str,
    detail: str,
) -> str:
    """Formats PreToolUse error when an unsafe sibling is chained with upload."""
    return (
        f"{_PRE_UPLOAD_GATE_PREFIX}:\n"
        "  Cannot chain a HEAD-mutating command with a Gerrit upload in the "
        "same shell command.\n"
        f"  Reason: {detail}\n"
        f"  Run '{sibling_text}' in a separate command first, audit HEAD "
        "via `aemu_prepare_review_swarm(target=\"HEAD\")`, and then run "
        f"'{upload_text}' on its own.")


def _resolve_segment_repo_dirs(
    seg: ScannedShellSegment,
    kind: UploadSegmentKind,
    eff_cwd: str,
) -> tuple[list[Path], Optional[str]]:
    """Resolves target Git repository dir(s) & optional branch hint."""
    base = Path(eff_cwd).expanduser().resolve()
    if kind == UploadSegmentKind.GIT_PUSH and seg.parsed_git is not None:
        pg = seg.parsed_git
        if seg.cwd_is_tainted and not git_segment_has_explicit_abs_repo(seg):
            pg = parse_git_argv(
                seg.argv[1:],
                command_cwd=base,
                env_overrides=seg.env_overrides,
                argv0=seg.executable or "git",
            )
        if pg.git_dir_override is not None:
            gd_path = _resolve_relative_to_base(pg.git_dir_override, base)
            if gd_path.name == ".git" and gd_path.is_dir():
                cand_root = gd_path.parent.resolve()
                if (cand_root / ".git").resolve() == gd_path:
                    return [resolve_git_repo_dir(repo_dir=cand_root)], None
            raise ValueError(
                f"Cannot verify custom git-dir override '{gd_path}' "
                "against review-swarm cache."
            )
        cand = Path(pg.effective_cwd)
        if not cand.is_absolute():
            cand = base / cand
        return [resolve_git_repo_dir(repo_dir=cand.resolve())], None
    if kind == UploadSegmentKind.REPO_UPLOAD and seg.parsed_repo is not None:
        branch_hint = seg.parsed_repo.branch_override
        projects = seg.parsed_repo.projects
        if not projects:
            return [
                resolve_git_repo_dir(repo_dir=base, branch_hint=branch_hint)
            ], branch_hint
        resolved_dirs: list[Path] = []
        for proj in projects:
            cand = _resolve_relative_to_base(proj, base)
            if not cand.is_dir():
                raise ValueError(
                    f"Explicit repo upload project '{proj}' does not resolve "
                    f"to a directory under '{base}'."
                )
            if not (cand / ".repo").is_dir() and _probe_git_toplevel(
                    cand) is None:
                raise ValueError(
                    f"Explicit repo upload project '{proj}' ('{cand}') is "
                    "not a Git repository."
                )
            resolved = resolve_git_repo_dir(
                repo_dir=cand, branch_hint=branch_hint)
            if resolved not in resolved_dirs:
                resolved_dirs.append(resolved)
        return resolved_dirs, branch_hint
    rem, _ = strip_emu_cli_globals(seg.argv[1:])
    repo_arg = extract_emu_repo_arg(rem)
    if repo_arg:
        return [
            resolve_git_repo_dir(
                repo_dir=_resolve_relative_to_base(repo_arg, base))
        ], None
    return [resolve_git_repo_dir(repo_dir=base)], None


def _merged_env(seg_env: Mapping[str, str]) -> dict[str, str]:
    merged = dict(os.environ)
    for k, v in seg_env.items():
        merged[k] = v
    return merged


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
    policy = actor_policy if actor_policy is not None else resolve_actor_policy(
    )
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
                    f"{_PRE_UPLOAD_GATE_PREFIX}: Review-swarm bypass "
                    f"({', '.join(blocked)}) is prohibited under ENFORCE "
                    "state-gate mode.",
                )

        arg_err = validate_upload_segment(seg, kind, cwd_tainted, policy)
        if arg_err is not None:
            return (False, arg_err)

        skip_env = env_map.get("AEMU_SKIP_REVIEW_SWARM") == "1"
        if has_skip_flag or skip_env:
            last_ok_msg = (
                "Allowed Gerrit upload (pre-upload review-swarm bypassed via "
                "--skip-review-swarm / AEMU_SKIP_REVIEW_SWARM=1)")
            continue

        try:
            repo_dirs, branch_hint = _resolve_segment_repo_dirs(
                seg, kind, eff_cwd)
            bundles = [
                (
                    repo_dir,
                    prepare_review_swarm_bundle(
                        commit="HEAD",
                        repo_dir=repo_dir,
                        cache_root=review_swarm_cache_root,
                        branch_hint=branch_hint,
                    ),
                )
                for repo_dir in repo_dirs
            ]
        except Exception as exc:
            return (
                False,
                f"{_PRE_UPLOAD_GATE_PREFIX}: Could not inspect HEAD commit "
                f"from '{eff_cwd}' ({exc}). Call MCP tool "
                '`aemu_prepare_review_swarm(target="HEAD", '
                'repo_dir="<git-repo-path>")` and execute '
                "`run_workflow(ScriptPath=...)` before uploading.",
            )
        allow_findings = (env_map.get("AEMU_ALLOW_REVIEW_FINDINGS") == "1" and
                          policy.state_gate_mode != StateGateMode.ENFORCE)
        for repo_dir, bundle in bundles:
            allowed, msg = _verify_cached_review_payload(
                bundle, repo_dir, allow_findings=allow_findings)
            if not allowed:
                return (False, msg)
            last_ok_msg = msg

    return (True, last_ok_msg)


__all__ = [
    "DEFAULT_SIBLING_POLICY",
    "REPO_UPLOAD_VALUE_FLAGS",
    "SiblingSegmentSafetyPolicy",
    "evaluate_upload_command",
    "first_regex_group",
    "resolve_command_cwd",
    "resolve_command_repo_dir",
]
