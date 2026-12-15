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

"""History and publish handlers for `emu-dev-cli code-health`."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from core.command import CommandResult
from lib.output import format_markdown_table, print_result

from .ab_history import collect_emu_coverage_history
from .constants import (
    DEFAULT_ADH_CACHE_DIR,
    DEFAULT_CACHE_DIR,
    DEFAULT_GCS_BUCKET,
    DEFAULT_GCS_OBJECT,
    DEFAULT_HISTORY_LIMIT,
    EMU_TARGET_BY_PLATFORM,
    PLATFORM_LINUX,
    REPO_EMU_MAIN_NEXT,
)
from .handlers import fmt_pct
from .html_renderer import render_code_health_html
from .payload import build_dashboard_payload, upload_html_to_gcs


def run_history_cmd(args: argparse.Namespace) -> CommandResult:
    """Handles 'emu-dev-cli code-health history [path]'."""
    json_mode = getattr(args, "json", False)
    path_filter = (getattr(args, "path", "") or "").strip("/")
    platform = getattr(args, "platform", PLATFORM_LINUX)
    limit = getattr(args, "limit", DEFAULT_HISTORY_LIMIT)
    include_generated = getattr(args, "include_generated", False)
    token = getattr(args, "token", None)

    if platform not in EMU_TARGET_BY_PLATFORM:
        return print_result(
            {
                "status": "error",
                "summary": (
                    f"Coverage history is not yet collected for platform '{platform}'. "
                    "Use --platform linux or --platform macos."
                ),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    if path_filter and path_filter not in ("goldfish", "gfxstream"):
        return print_result(
            {
                "status": "error",
                "summary": (
                    "Historical trends currently support top-level directories "
                    f"('goldfish' or 'gfxstream') or overall (''). Got: '{path_filter}'."
                ),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    target = EMU_TARGET_BY_PLATFORM[platform]
    try:
        entries = collect_emu_coverage_history(
            limit=limit, target=target, token=token
        )
    except (RuntimeError, OSError, ValueError) as exc:
        return print_result(
            {
                "status": "error",
                "summary": f"Failed to collect coverage history: {exc}",
                "error_message": str(exc),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    bucket_key = "all" if include_generated else "hand"
    rows = []
    normalized_points: list[dict[str, Any]] = []
    prev_lp: float | None = None

    for item in entries:
        src = (
            item.get("dirs", {}).get(path_filter, {}) if path_filter else item
        )
        b_stats = src.get(bucket_key, {})
        lp = b_stats.get("line_pct")
        bp = b_stats.get("branch_pct")
        fp = b_stats.get("func_pct")
        delta_lp = (
            round(lp - prev_lp, 2)
            if (lp is not None and prev_lp is not None)
            else None
        )
        delta_str = f"{delta_lp:+.2f}%" if delta_lp is not None else "—"
        prev_lp = lp if lp is not None else prev_lp

        point = {
            "build_id": item.get("build_id", ""),
            "completed_at": item.get("completed_at", ""),
            "files": b_stats.get("files", 0),
            "lh": b_stats.get("lh", 0),
            "lf": b_stats.get("lf", 0),
            "line_pct": lp,
            "delta_line_pct": delta_lp,
            "branch_pct": bp,
            "func_pct": fp,
        }
        normalized_points.append(point)
        rows.append(
            [
                f"#{point['build_id']}",
                point["completed_at"] or "—",
                point["files"],
                fmt_pct(lp),
                f"{point['lh']} / {point['lf']}",
                delta_str,
                fmt_pct(bp),
                fmt_pct(fp),
            ]
        )

    headers = [
        "Build ID",
        "Completed (UTC)",
        "Files",
        "Line %",
        "Lines",
        "Δ Line %",
        "Branch %",
        "Func %",
    ]
    md_table = format_markdown_table(headers, rows)
    scope_label = (
        f"{path_filter} ({platform})"
        if path_filter
        else f"emu-main-next {platform} overall"
    )
    gen_label = "including generated" if include_generated else "hand-written"
    if normalized_points:
        first_pt = normalized_points[0]
        last_pt = normalized_points[-1]
        net_delta = (last_pt["line_pct"] or 0.0) - (first_pt["line_pct"] or 0.0)
        summary_text = (
            f"Coverage trend for {scope_label} ({gen_label}, {len(normalized_points)} builds "
            f"#{first_pt['build_id']} → #{last_pt['build_id']}): "
            f"{fmt_pct(first_pt['line_pct'])} → {fmt_pct(last_pt['line_pct'])} lines ({net_delta:+.2f}%)"
        )
    else:
        summary_text = f"No historical coverage builds found for {scope_label}."

    payload: dict[str, Any] = {
        "status": "success",
        "summary": summary_text,
        "repo": REPO_EMU_MAIN_NEXT,
        "platform": platform,
        "target": target,
        "suite": "unit",
        "path_filter": path_filter,
        "include_generated": include_generated,
        "count": len(normalized_points),
        "builds": normalized_points,
    }
    if not json_mode:
        payload["markdown_table"] = md_table

    return print_result(payload, json_mode=json_mode, is_error=False)


def run_publish_cmd(args: argparse.Namespace) -> CommandResult:
    """Handles 'emu-dev-cli code-health publish'."""
    json_mode = getattr(args, "json", False)
    build_id = getattr(args, "build_id", None)
    local_lcov_str = getattr(args, "local_lcov", None)
    local_lcov = Path(local_lcov_str) if local_lcov_str else None
    macos_build_id = getattr(args, "macos_build_id", None)
    macos_local_lcov_str = getattr(args, "macos_local_lcov", None)
    macos_local_lcov = (
        Path(macos_local_lcov_str) if macos_local_lcov_str else None
    )
    adh_dir = Path(getattr(args, "adh_dir", None) or DEFAULT_ADH_CACHE_DIR)
    out_str = getattr(args, "out", None)
    out_path = Path(out_str) if out_str else DEFAULT_CACHE_DIR / "index.html"
    upload_gcs = getattr(args, "upload_gcs", False)
    gcs_bucket = getattr(args, "gcs_bucket", DEFAULT_GCS_BUCKET)
    gcs_object = getattr(args, "gcs_object", DEFAULT_GCS_OBJECT)
    token = getattr(args, "token", None)

    try:
        payload = build_dashboard_payload(
            build_id=build_id,
            local_lcov=local_lcov,
            adh_dir=adh_dir,
            token=token,
            upload_history_gcs=upload_gcs,
            gcs_bucket=gcs_bucket,
            macos_build_id=macos_build_id,
            macos_local_lcov=macos_local_lcov,
        )
        html = render_code_health_html(payload)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(html, encoding="utf-8")

        gcs_uri = None
        if upload_gcs:
            gcs_uri = upload_html_to_gcs(
                out_path,
                bucket=gcs_bucket,
                object_name=gcs_object,
                token=token,
            )
    except (RuntimeError, OSError, ValueError) as exc:
        return print_result(
            {
                "status": "error",
                "summary": f"Failed to build or publish code-health webpage: {exc}",
                "error_message": str(exc),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    emu_platforms = (
        payload.get("repos", {})
        .get(REPO_EMU_MAIN_NEXT, {})
        .get("platforms", {})
    )
    emu_bid = emu_platforms.get("linux", {}).get("build_id", "unknown")
    emu_macos_bid = emu_platforms.get("macos", {}).get("build_id", "pending")
    size_bytes = out_path.stat().st_size
    summary = (
        f"Built code-health webpage at {out_path} "
        f"({size_bytes:,} bytes, linux #{emu_bid}, macos #{emu_macos_bid})"
    )
    if gcs_uri:
        summary += f" and uploaded to {gcs_uri}"

    res_data: dict[str, Any] = {
        "status": "success",
        "summary": summary,
        "output_html": str(out_path),
        "size_bytes": size_bytes,
        "emu_build_id": emu_bid,
        "emu_macos_build_id": emu_macos_bid,
    }
    if gcs_uri:
        res_data["gcs_uri"] = gcs_uri

    return print_result(res_data, json_mode=json_mode, is_error=False)
