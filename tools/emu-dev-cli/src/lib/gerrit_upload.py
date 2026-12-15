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
"""`repo upload` wrapper over `core.git.GitService`."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import re
from typing import Any

from core.actor_policy import ActorPolicy, StateGateMode
from core.errors import UsageError
from core.git import GitService, ProdGitService
from core.process import ProcessRunner
from core.repo_policy_guard import resolve_repo_actor_policy
from lib.gerrit_policy import enforce_upload_policy


def upload_cl(
    repo_path: Path | str,
    presubmit: bool = True,
    *,
    notify: str = "OWNER",
    extra_options: Sequence[str] = (),
    git_service: GitService | None = None,
    process_runner: ProcessRunner | None = None,
    actor_policy: ActorPolicy | None = None,
    branch_current_only: bool = True,
    no_verify: bool = False,
) -> dict[str, Any]:
    """Configures `push.negotiate=false` and uploads via `GitService.run_repo_upload`.

    When `git_service` is supplied, `process_runner` is ignored and all git /
    `repo upload` invocations run through `git_service`. When `branch_current_only`
    is True (default), adds `--cbr` so only the current branch is uploaded; set
    `no_verify=True` to append `--no-verify` upfront.

    Automatically retries once on missing-upstream errors (`git branch
    --set-upstream-to ...`) and, when `state_gate_mode` is not `ENFORCE`, once
    with `--no-verify` when prompted by repo hooks (skipped on timeout).

    Raises `UsageError` for blank `repo_path`, `EmuCliError` on `ActorPolicy` /
    `pre_push_hook` / safety-guard violations, and `RuntimeError` if upload fails
    or times out.
    """
    if not str(repo_path).strip():
        raise UsageError(
            "repo_path must be a non-empty directory path.",
            remediation=(
                "Pass a valid repository directory path (e.g. Path('.'))."),
        )
    raw_bound = (
        getattr(git_service, "actor_policy", None)
        if git_service is not None
        else None
    )
    bound_policy = raw_bound if isinstance(raw_bound, ActorPolicy) else None
    effective_actor_policy = resolve_repo_actor_policy(bound_policy, actor_policy)
    policy, eff_notify, cleaned_extra = enforce_upload_policy(
        presubmit=presubmit,
        notify=notify,
        extra_options=extra_options,
        actor_policy=effective_actor_policy,
    )
    target_repo = Path(repo_path)
    git = git_service or ProdGitService(
        process_runner, default_cwd=target_repo, actor_policy=policy)
    git.set_config("push.negotiate", "false", cwd=target_repo, check=False)
    repo_args = ["upload", "."]
    if branch_current_only:
        repo_args.append("--cbr")
    repo_args.extend(["-y", "-o", "nokeycheck", "-o", f"notify={eff_notify}"])
    if presubmit:
        repo_args.extend(["--label", "Presubmit-Ready+1"])
    for opt in cleaned_extra:
        repo_args.extend(["-o", opt])
    if no_verify:
        repo_args.append("--no-verify")

    res = git.run_repo_upload(target_repo,
                              repo_args,
                              actor_policy=policy,
                              check=False)
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    if res.returncode != 0 and not res.timed_out:
        upstream_match = re.search(r"git branch --set-upstream-to\s+(\S+)",
                                   combined)
        if upstream_match:
            upstream_ref = upstream_match.group(1).strip()
            git.run_git(
                ["branch", "--set-upstream-to", upstream_ref],
                cwd=target_repo,
                check=False,
            )
            res = git.run_repo_upload(target_repo,
                                      repo_args,
                                      actor_policy=policy,
                                      check=False)
            combined = (res.stdout or "") + "\n" + (res.stderr or "")

    saw_no_verify_prompt = False
    if (not res.ok and not res.timed_out and
            "--no-verify" in combined and "--no-verify" not in repo_args):
        if policy.state_gate_mode != StateGateMode.ENFORCE:
            res = git.run_repo_upload(
                target_repo,
                [*repo_args, "--no-verify"],
                actor_policy=policy,
                check=False,
            )
            combined = (res.stdout or "") + "\n" + (res.stderr or "")
        else:
            saw_no_verify_prompt = True

    if not res.ok:
        detail = combined.strip()
        if res.timed_out:
            raise RuntimeError(f"repo upload timed out in '{target_repo}' "
                               f"(exit {res.returncode}):\n{detail}")
        hint = (
            "\nNote: StateGateMode.ENFORCE suppressed '--no-verify' retry; "
            "resolve the pre-upload hook findings before retrying."
            if saw_no_verify_prompt
            else ""
        )
        raise RuntimeError(f"repo upload failed in '{target_repo}' "
                           f"(exit {res.returncode}):\n{detail}{hint}")
    return {
        "status": "success",
        "repo_path": str(target_repo),
        "presubmit": presubmit,
        "notify": eff_notify,
        "output": combined.strip(),
    }
