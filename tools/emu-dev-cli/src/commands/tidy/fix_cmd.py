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

"""CLI command coordinator for emu-dev-cli tidy fix."""

import argparse
import logging
import os
from pathlib import Path
import sys
from typing import Optional

from commands.source_directory import get_source_directory
from commands.tidy.tx_helpers import (
    find_active_transaction_repo,
    handle_abort_transaction,
    render_status_result,
    resolve_tidy_repo_dir,
)
from core.command import CommandResult, META_KEY_ALREADY_RENDERED
from core.context import ExecutionContext
from lib.agent_dispatcher import AgentDispatcher
from lib.bazel import BazelRunner
from lib.compiler_oracle import CompilerOracle
from lib.git_transaction import GitTransactionContext
from lib.level1_engine import Level1RefactoringEngine
from lib.output import print_result, print_status
from lib.target_resolver import resolve_dependent_targets, resolve_report_targets
import lib.tidy_engine
from lib.tidy_engine import (
    GitNativeRefactoringEngine,
    RefactoringConfig,
    finalize_transaction,
)
import lib.tidy_runner
from lib.tidy_parser import normalize_tidy_level

logger = logging.getLogger(__name__)


def _run_tidy_fix_single_level(
    args: argparse.Namespace | RefactoringConfig,
    emit_json_result: bool = True,
    *,
    ctx: Optional[ExecutionContext] = None,
) -> CommandResult:
    """Runs closed-loop automated remediation supporting Level 1 and Levels 2-4 transactions."""
    cfg = RefactoringConfig.from_namespace(args, emit_json_result=emit_json_result)
    json_mode = cfg.json_mode
    source_dir = get_source_directory("emu-main-next") or os.getcwd()
    target = cfg.target or None
    level = normalize_tidy_level(cfg.level)
    continue_tx = cfg.continue_tx
    git_service = ctx.git_service if ctx is not None else None
    actor_policy = ctx.actor_policy if ctx is not None else None
    process_runner = ctx.process_runner if ctx is not None else None

    # 1. Handle --abort
    if getattr(args, "abort", False):
        return handle_abort_transaction(
            source_dir,
            target,
            ctx,
            json_mode=json_mode,
            tx_cls=GitTransactionContext,
        )

    # 2. Handle --continue
    if continue_tx:
        repo_dir, tx, active = find_active_transaction_repo(
            source_dir, target, ctx, tx_cls=GitTransactionContext
        )
        if not active:
            if json_mode:
                return print_result(
                    {
                        "status": "error",
                        "action": "tidy fix --continue",
                        "message": "No active transaction found in Git trailers to continue.",
                    },
                    json_mode=True,
                    is_error=True,
                )
            print(
                "Error: No active transaction found in Git trailers to continue.",
                file=sys.stderr,
            )
            return CommandResult.failure(
                "No active transaction found in Git trailers to continue.",
                action="tidy fix --continue",
                metadata={META_KEY_ALREADY_RENDERED: True},
            )
        print_status(
            f"Resuming transaction for target {active.target} at Level {active.level} (Anchor: {active.anchor_commit[:8]})...",
            json_mode=json_mode,
        )
        target = active.target
        if not (repo_dir / ".git").exists():
            repo_dir = resolve_tidy_repo_dir(source_dir, target, ctx)
            tx.workspace_root = repo_dir
        level = active.level
        tx._anchor_commit = active.anchor_commit
        tx._target = target
        tx._level = level
    else:
        if not target:
            if json_mode:
                return print_result(
                    {
                        "status": "error",
                        "action": "tidy fix",
                        "message": "Target is required unless using --continue, --abort, or --status.",
                    },
                    json_mode=True,
                    is_error=True,
                )
            print(
                "Error: Target is required unless using --continue, --abort, or --status.",
                file=sys.stderr,
            )
            return CommandResult.failure(
                "Target is required unless using --continue, --abort, or --status.",
                action="tidy fix",
                metadata={META_KEY_ALREADY_RENDERED: True},
            )
        repo_dir = resolve_tidy_repo_dir(source_dir, target, ctx)
        tx = GitTransactionContext(
            workspace_root=repo_dir, target=target, git_service=git_service
        )

    test_target = cfg.test_target
    model = cfg.model
    dry_run = cfg.dry_run
    force = cfg.force
    upload = cfg.upload
    bug_id = cfg.bug_id
    checks = cfg.checks

    runner = BazelRunner(source_dir=source_dir)
    oracle = CompilerOracle(runner=runner)
    dispatcher = AgentDispatcher()
    report_targets = resolve_report_targets(runner, target)
    if not report_targets:
        msg = f"Could not resolve any actionable tidy targets for pattern '{target}'."
        return print_result(
            {
                "status": "error",
                "action": "tidy fix",
                "summary": msg,
                "target": target,
                "message": msg,
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )
    report_target = report_targets[0]
    cfg = cfg.with_updates(
        target=target,
        report_target=report_target,
        level=level,
    )

    # =========================================================================
    # LEVEL 1: Deterministic Native AST Fixes
    # =========================================================================
    if level == 1:
        l1_engine = Level1RefactoringEngine(runner, oracle, dispatcher, source_dir)
        l1_engine.run_level1_remediation(
            target=target,
            report_target=report_target,
            tx=tx,
            test_target=test_target,
            checks=checks,
            model=model,
            dry_run=dry_run,
            force=force,
            continue_tx=continue_tx,
            bug_id=bug_id,
            upload=upload,
            git_service=git_service,
            process_runner=process_runner,
            actor_policy=actor_policy,
            repo_dir=repo_dir,
        )
        if json_mode and emit_json_result:
            return print_result(
                {
                    "status": "success",
                    "action": "tidy fix",
                    "target": target,
                    "level": level,
                    "dry_run": dry_run,
                },
                json_mode=True,
            )
        return CommandResult.success(
            action="tidy fix",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )

    # =========================================================================
    # LEVELS 2-4: Compiler-Guided Git-Native Transaction Loop
    # =========================================================================
    print_status(
        f"\n[Phase 1] Building diagnostic report for {report_target}...",
        json_mode=json_mode,
    )
    runner.build(
        [report_target],
        flags=["--@aemu//tools/clang_tidy:clang_tidy_enabled=true"],
        check=False,
    )
    yaml_file = lib.tidy_engine._find_yaml_file(runner, report_target, source_dir)
    if not yaml_file or not yaml_file.exists():
        if json_mode and emit_json_result:
            return print_result(
                {
                    "status": "success",
                    "action": "tidy fix",
                    "target": target,
                    "level": level,
                    "diagnostics_count": 0,
                },
                json_mode=True,
            )
        elif not json_mode:
            print("✨ Target is clean! Zero diagnostics found.")
        return CommandResult.success(
            action="tidy fix",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )

    diagnostics = lib.tidy_runner.parse_fixes_yaml(str(yaml_file))
    active_diags = lib.tidy_runner.filter_diagnostics_by_level(
        diagnostics, max_level=level, checks=checks
    )
    level_diags = [d for d in active_diags if d.level == level]

    # Process from the end of the file backwards to prevent offset desyncs on sequential commits
    level_diags.sort(
        key=lambda d: (d.file_path, -d.replacements[0].offset if d.replacements else 0)
    )

    if not level_diags:
        if json_mode and emit_json_result:
            return print_result(
                {
                    "status": "success",
                    "action": "tidy fix",
                    "target": target,
                    "level": level,
                    "diagnostics_count": 0,
                },
                json_mode=True,
            )
        elif not json_mode:
            print(
                f"✨ Target {target} is clean for Level {level} (0 actionable diagnostics)."
            )
        return CommandResult.success(
            action="tidy fix",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )

    print_status(
        f"Found {len(level_diags)} Level {level} diagnostics to refactor.",
        json_mode=json_mode,
    )

    if dry_run:
        if json_mode and emit_json_result:
            symbols = []
            for d in level_diags:
                o_sym, n_sym = lib.tidy_engine._extract_rename_symbols(d)
                symbols.append(
                    {"old": o_sym, "new": n_sym, "file": d.file_path, "line": d.line}
                )
            return print_result(
                {
                    "status": "success",
                    "action": "tidy fix",
                    "target": target,
                    "level": level,
                    "dry_run": True,
                    "symbols": symbols,
                },
                json_mode=True,
            )
        elif not json_mode:
            print(
                f"\n[Dry Run] Would refactor {len(level_diags)} symbol(s) across target {target} (Level {level}):"
            )
            for d in level_diags:
                o_sym, n_sym = lib.tidy_engine._extract_rename_symbols(d)
                print(f"  • '{o_sym}' -> '{n_sym}' ({d.file_path}:{d.line})")
        return CommandResult.success(
            action="tidy fix",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )

    if not continue_tx:
        anchor = tx.start_transaction(target=target, level=level, force=force)
        print_status(
            f"\n[Transaction Started] Anchor commit: {anchor[:8]} for {target} (Level {level})",
            json_mode=json_mode,
        )

    compilation_targets = resolve_dependent_targets(runner, target, level=level)
    engine = GitNativeRefactoringEngine(runner, oracle, dispatcher, source_dir)

    engine.run_refactoring_loop(
        target=target,
        compilation_targets=compilation_targets,
        level_diags=level_diags,
        tx=tx,
        level=level,
        model=model,
        report_target=report_target,
        test_target=test_target,
        checks=checks,
        force=force,
    )

    finalize_transaction(
        tx,
        target,
        level,
        bug_id,
        test_target,
        upload,
        checks,
        git_service=git_service,
        process_runner=process_runner,
        actor_policy=actor_policy,
        repo_dir=repo_dir,
    )
    if json_mode and emit_json_result:
        return print_result(
            {
                "status": "success",
                "action": "tidy fix",
                "target": target,
                "level": level,
                "diagnostics_count": len(level_diags),
            },
            json_mode=True,
        )
    return CommandResult.success(
        action="tidy fix",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def handle_tidy_fix(
    args: argparse.Namespace, ctx: Optional[ExecutionContext] = None
) -> CommandResult:
    """Runs automated remediation sequentially from Level 1 up to the requested level."""
    is_json = getattr(args, "json", False)
    if getattr(args, "status", False):
        source_dir = get_source_directory("emu-main-next") or os.getcwd()
        target = getattr(args, "target_flag", None) or getattr(args, "target", None)
        _, _, active = find_active_transaction_repo(
            source_dir, target, ctx, tx_cls=GitTransactionContext
        )
        return render_status_result(active, is_json=is_json)

    if getattr(args, "abort", False):
        return _run_tidy_fix_single_level(args, emit_json_result=True, ctx=ctx)

    if getattr(args, "continue_tx", False):
        return _run_tidy_fix_single_level(args, emit_json_result=True, ctx=ctx)

    target_level = normalize_tidy_level(getattr(args, "level", 1))

    # Sequentially execute levels
    last_result = CommandResult.success(
        action="tidy fix",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )
    for lvl in range(1, target_level + 1):
        print_status(
            f"\n=======================================================\n"
            f"            EXECUTING TIDY LEVEL {lvl}                  \n"
            f"=======================================================",
            json_mode=is_json,
        )
        args.level = lvl
        last_result = _run_tidy_fix_single_level(
            args, emit_json_result=(lvl == target_level), ctx=ctx
        )
        if not last_result.ok:
            return last_result
    return last_result
