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
"""Transaction discovery and status/abort helpers for `tidy fix`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from core.command import CommandResult, META_KEY_ALREADY_RENDERED
from core.context import ExecutionContext
from core.errors import UsageError
from lib.git_transaction import (
    ActiveTransaction,
    GitTransactionContext,
    resolve_git_repo_for_target,
)
from lib.output import print_result, print_status

SUBPROJECT_CANDIDATES: tuple[str, ...] = (
    "hardware/generic/goldfish",
    "hardware/google/aemu",
    "external/qemu",
)


def resolve_tidy_repo_dir(
    source_dir: str,
    target: Optional[str],
    ctx: Optional[ExecutionContext],
) -> Path:
    """Resolves the Git repository directory for a tidy Bazel `target`."""
    root = Path(source_dir)
    if not target:
        return root
    return resolve_git_repo_for_target(
        target,
        root_hint=root,
        git_service=ctx.git_service if ctx is not None else None,
        process_runner=ctx.process_runner if ctx is not None else None,
    )


def _candidate_repo_dirs(root: Path) -> list[Path]:
    """Builds deduplicated candidate repo paths to probe when `target` is None."""
    sub_dirs = [
        root / rel
        for rel in SUBPROJECT_CANDIDATES
        if (root / rel / ".git").exists()
    ]
    raw: list[Path] = []
    if (root / ".git").exists() or not sub_dirs:
        raw.append(root)
    raw.extend(sub_dirs)

    candidates: list[Path] = []
    seen: set[Path] = set()
    for path in raw:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        candidates.append(path)
    return candidates


def find_active_transaction_repo(
    source_dir: str,
    target: Optional[str],
    ctx: Optional[ExecutionContext],
    *,
    tx_cls: Any = GitTransactionContext,
) -> tuple[Path, Any, Optional[ActiveTransaction]]:
    """Finds the active tidy transaction repo, probing known sub-repos if needed.

    When `target` is provided, checks only the sub-repo resolved for `target`.
    When `target` is omitted (e.g. `tidy fix --status/--continue/--abort` inside
    a `repo` superproject), probes known sub-repos containing `.git` and fails
    closed with `UsageError` if more than one holds an active transaction.
    """
    git_service = ctx.git_service if ctx is not None else None
    if target:
        repo_dir = resolve_tidy_repo_dir(source_dir, target, ctx)
        tx = tx_cls(workspace_root=repo_dir,
                    target=target,
                    git_service=git_service)
        active = tx.get_active_transaction(workspace_root=repo_dir,
                                           git_service=git_service)
        return repo_dir, tx, active

    root = Path(source_dir)
    found: list[tuple[Path, Any, ActiveTransaction]] = []
    for cand in _candidate_repo_dirs(root):
        tx = tx_cls(workspace_root=cand, target=None, git_service=git_service)
        active = tx.get_active_transaction(workspace_root=cand,
                                           git_service=git_service)
        if active is not None:
            found.append((cand, tx, active))

    if len(found) > 1:
        repos = ", ".join(str(cand) for cand, _, _ in found)
        raise UsageError(
            "Multiple active tidy transactions detected across sub-repos "
            f"({repos}); specify --target to disambiguate.",
            remediation=(
                "Re-run with --target <label> (e.g. "
                "@goldfish//... or @aemu//...) to select the repository."),
        )
    if len(found) == 1:
        return found[0]
    fallback_tx = tx_cls(workspace_root=root,
                         target=None,
                         git_service=git_service)
    return root, fallback_tx, None


def render_status_result(active: Optional[ActiveTransaction], *,
                         is_json: bool) -> CommandResult:
    """Prints and returns the `CommandResult` for `tidy fix --status`."""
    if is_json:
        if active:
            payload: dict[str, Any] = {
                "active": True,
                "target": active.target,
                "level": active.level,
                "anchor_commit": active.anchor_commit,
                "latest_symbol_old": active.latest_symbol_old,
                "latest_symbol_new": active.latest_symbol_new,
                "status": active.status,
            }
        else:
            payload = {
                "active": False,
                "message": "No active tidy transaction found.",
            }
        print(json.dumps(payload, indent=2))
    elif active:
        print("Active Tidy Refactoring Transaction:")
        print(f"  • Target:        {active.target}")
        print(f"  • Level:         {active.level}")
        print(f"  • Anchor Commit: {active.anchor_commit[:8]}")
        print(f"  • Last Symbol:   "
              f"{active.latest_symbol_old} -> {active.latest_symbol_new}")
        print(f"  • Status:        {active.status}")
    else:
        print("ℹ️ No active tidy refactoring transaction found in Git history.")
    return CommandResult.success(
        action="tidy fix --status",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def handle_abort_transaction(
    source_dir: str,
    target: Optional[str],
    ctx: Optional[ExecutionContext],
    *,
    json_mode: bool,
    tx_cls: Any = GitTransactionContext,
) -> CommandResult:
    """Aborts an active tidy transaction (probing sub-repos when target is None)."""
    _, tx, active = find_active_transaction_repo(source_dir,
                                                 target,
                                                 ctx,
                                                 tx_cls=tx_cls)
    if not active:
        if json_mode:
            return print_result(
                {
                    "status": "success",
                    "action": "tidy fix --abort",
                    "aborted": False,
                    "message": "No active transaction found to abort.",
                },
                json_mode=True,
            )
        print("No active transaction found to abort.")
        return CommandResult.success(
            action="tidy fix --abort",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )
    print_status(
        f"Aborting transaction for {active.target} and rolling back to "
        f"anchor {active.anchor_commit[:8]}...",
        json_mode=json_mode,
    )
    tx.abort_transaction(anchor_commit=active.anchor_commit)
    if json_mode:
        return print_result(
            {
                "status": "success",
                "action": "tidy fix --abort",
                "aborted": True,
                "target": active.target,
                "anchor_commit": active.anchor_commit,
            },
            json_mode=True,
        )
    print(
        "✅ Successfully aborted transaction. Working tree restored to clean baseline."
    )
    return CommandResult.success(
        action="tidy fix --abort",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )
