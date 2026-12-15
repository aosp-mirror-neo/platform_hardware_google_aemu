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

"""Query handlers (`coverage`, `uncovered`, `excluded-tests`) for code-health."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from core.command import CommandResult
from lib.output import format_markdown_table, print_result

from .constants import (
    DEFAULT_ADH_CACHE_DIR,
    DEFAULT_SUITE_BY_REPO,
    PLATFORM_LINUX,
    REPO_EMU_MAIN_NEXT,
    REPO_STUDIO_MAIN,
    get_trust_info,
)
from .fetcher import resolve_suite_lcov
from .lcov_parser import (
    normalize_adh_path,
    normalize_emu_path,
    parse_lcov,
    parse_lcov_file_detail,
)
from .lcov_rollup import aggregate_coverage


def fmt_pct(pct: float | None) -> str:
    """Formats a coverage percentage to 1 decimal place or an em-dash."""
    return f"{pct:.1f}%" if pct is not None else "—"


def _resolve_suite_arg(repo: str, suite: str | None) -> str:
    if suite:
        return suite
    return DEFAULT_SUITE_BY_REPO.get(repo, "unit")


def _sort_entries(
    entries: list[dict[str, Any]], sort_key: str
) -> list[dict[str, Any]]:
    if sort_key == "name":
        return sorted(entries, key=lambda e: (e["type"] != "dir", e["path"]))
    metric_col = {
        "line": "line_pct",
        "branch": "branch_pct",
        "func": "func_pct",
    }.get(sort_key, "line_pct")
    return sorted(
        entries,
        key=lambda e: (
            e[metric_col] is None,
            e[metric_col] if e[metric_col] is not None else 999.0,
            e["path"],
        ),
    )


def run_coverage_cmd(args: argparse.Namespace) -> CommandResult:
    """Handles 'emu-dev-cli code-health coverage [path]'."""
    json_mode = getattr(args, "json", False)
    repo = getattr(args, "repo", REPO_EMU_MAIN_NEXT)
    platform = getattr(args, "platform", PLATFORM_LINUX)
    suite = _resolve_suite_arg(repo, getattr(args, "suite", None))
    path_filter = getattr(args, "path", "") or ""
    depth = getattr(args, "depth", 1)
    list_files = getattr(args, "files", False)
    include_generated = getattr(args, "include_generated", False)
    sort_key = getattr(args, "sort", "name")
    limit = getattr(args, "limit", 50)
    build_id = getattr(args, "build_id", None)
    local_lcov_str = getattr(args, "local_lcov", None)
    local_lcov = Path(local_lcov_str) if local_lcov_str else None
    adh_dir = Path(getattr(args, "adh_dir", None) or DEFAULT_ADH_CACHE_DIR)
    token = getattr(args, "token", None)

    try:
        lcov_path, meta = resolve_suite_lcov(
            repo=repo,
            platform=platform,
            suite=suite,
            build_id=build_id,
            local_lcov=local_lcov,
            adh_dir=adh_dir,
            token=token,
        )
        normalizer = (
            normalize_adh_path
            if repo == REPO_STUDIO_MAIN
            else normalize_emu_path
        )
        files = parse_lcov(lcov_path, normalizer)
        rollup = aggregate_coverage(
            files,
            path_filter=path_filter,
            depth=depth,
            list_files=list_files,
            include_generated=include_generated,
        )
    except (RuntimeError, OSError, ValueError) as exc:
        return print_result(
            {
                "status": "error",
                "summary": f"Failed to load coverage: {exc}",
                "error_message": str(exc),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    stats = rollup["summary_stats"]
    entries = _sort_entries(rollup["entries"], sort_key)
    displayed_entries = entries[:limit] if limit and limit > 0 else entries

    headers = ["Path", "Type", "Files", "Line %", "Lines", "Branch %", "Func %"]
    rows = [
        [
            e["path"],
            e["type"],
            e["file_count"],
            fmt_pct(e["line_pct"]),
            f"{e['lh']} / {e['lf']}",
            fmt_pct(e["branch_pct"]),
            fmt_pct(e["func_pct"]),
        ]
        for e in displayed_entries
    ]
    md_table = format_markdown_table(headers, rows)

    scope_label = path_filter or "all directories"
    build_label = meta.get("build_id") or meta.get("commit_short_sha") or "latest"
    summary_text = (
        f"Coverage for {scope_label} ({repo} {platform} {suite}, #{build_label}): "
        f"{fmt_pct(stats['line_pct'])} lines ({stats['lh']}/{stats['lf']}), "
        f"{fmt_pct(stats['branch_pct'])} branches ({stats['brh']}/{stats['brf']}), "
        f"{fmt_pct(stats['func_pct'])} functions ({stats['fnh']}/{stats['fnf']}) "
        f"across {stats['file_count']} files"
    )

    payload: dict[str, Any] = {
        "status": "success",
        "summary": summary_text,
        "repo": repo,
        "platform": platform,
        "suite": suite,
        "path_filter": path_filter,
        "build_info": meta,
        "summary_stats": stats,
        "entries": displayed_entries,
        "total_entries": len(entries),
    }
    if not json_mode:
        payload["markdown_table"] = md_table

    return print_result(payload, json_mode=json_mode, is_error=False)


def run_uncovered_cmd(args: argparse.Namespace) -> CommandResult:
    """Handles 'emu-dev-cli code-health uncovered <file>'."""
    json_mode = getattr(args, "json", False)
    repo = getattr(args, "repo", REPO_EMU_MAIN_NEXT)
    platform = getattr(args, "platform", PLATFORM_LINUX)
    suite = _resolve_suite_arg(repo, getattr(args, "suite", None))
    target_file = getattr(args, "file", "")
    build_id = getattr(args, "build_id", None)
    local_lcov_str = getattr(args, "local_lcov", None)
    local_lcov = Path(local_lcov_str) if local_lcov_str else None
    adh_dir = Path(getattr(args, "adh_dir", None) or DEFAULT_ADH_CACHE_DIR)
    token = getattr(args, "token", None)

    try:
        lcov_path, meta = resolve_suite_lcov(
            repo=repo,
            platform=platform,
            suite=suite,
            build_id=build_id,
            local_lcov=local_lcov,
            adh_dir=adh_dir,
            token=token,
        )
        normalizer = (
            normalize_adh_path
            if repo == REPO_STUDIO_MAIN
            else normalize_emu_path
        )
        detail = parse_lcov_file_detail(lcov_path, target_file, normalizer)
    except (RuntimeError, OSError, ValueError) as exc:
        return print_result(
            {
                "status": "error",
                "summary": f"Failed to inspect uncovered lines: {exc}",
                "error_message": str(exc),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    if detail.get("ambiguous"):
        matches = detail.get("matches", [])
        return print_result(
            {
                "status": "error",
                "summary": (
                    f"File query '{target_file}' matched {len(matches)} files. "
                    "Pass a more specific path."
                ),
                "matches": matches,
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    if not detail.get("found"):
        return print_result(
            {
                "status": "error",
                "summary": f"File '{target_file}' was not found in the {repo} {suite} LCOV report.",
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    ranges_str = ", ".join(detail["uncovered_line_ranges"]) or "none"
    summary_text = (
        f"{detail['path']}: {fmt_pct(detail['line_pct'])} lines "
        f"({detail['lh']}/{detail['lf']}), {detail['uncovered_lines_count']} uncovered lines"
    )
    payload: dict[str, Any] = {
        "status": "success",
        "summary": summary_text,
        "repo": repo,
        "platform": platform,
        "suite": suite,
        "build_info": meta,
        "path": detail["path"],
        "line_pct": detail["line_pct"],
        "branch_pct": detail["branch_pct"],
        "func_pct": detail["func_pct"],
        "lh": detail["lh"],
        "lf": detail["lf"],
        "brh": detail["brh"],
        "brf": detail["brf"],
        "fnh": detail["fnh"],
        "fnf": detail["fnf"],
        "uncovered_lines_count": detail["uncovered_lines_count"],
        "uncovered_line_ranges": detail["uncovered_line_ranges"],
        "uncovered_functions": detail["uncovered_functions"],
    }
    if not json_mode:
        payload["uncovered_ranges"] = ranges_str
        if detail["uncovered_functions"]:
            payload["uncovered_function_names"] = ", ".join(
                detail["uncovered_functions"][:20]
            )
    return print_result(payload, json_mode=json_mode, is_error=False)


def run_excluded_tests_cmd(args: argparse.Namespace) -> CommandResult:
    """Handles 'emu-dev-cli code-health excluded-tests'."""
    json_mode = getattr(args, "json", False)
    repo = getattr(args, "repo", REPO_EMU_MAIN_NEXT)
    platform = getattr(args, "platform", PLATFORM_LINUX)
    suite = _resolve_suite_arg(repo, getattr(args, "suite", None))

    trust = get_trust_info(repo, suite, platform)
    if not trust:
        return print_result(
            {
                "status": "error",
                "summary": (
                    f"Coverage is not yet configured for platform '{platform}' "
                    f"(suite '{suite}') on '{repo}'."
                ),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    excluded_groups = trust.get("excluded_groups", [])
    rows = [[g["title"], g["detail"]] for g in excluded_groups]
    md_table = format_markdown_table(["Excluded Group", "Details"], rows)

    payload: dict[str, Any] = {
        "status": "success",
        "summary": f"{trust['heading']} ({trust['summary_badge']})",
        "repo": repo,
        "platform": platform,
        "suite": suite,
        "heading": trust["heading"],
        "stage_badge": trust["stage_badge"],
        "summary_badge": trust["summary_badge"],
        "command": trust["command"],
        "command_notes": trust["command_notes"],
        "excluded_groups": excluded_groups,
    }
    if not json_mode:
        payload["markdown_table"] = md_table

    return print_result(payload, json_mode=json_mode, is_error=False)
