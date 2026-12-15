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

"""Execution handlers for `emu-dev-cli distribution` subcommands."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from core.command import CommandResult
from core.errors import EmuCliError
from lib.output import format_markdown_table, print_result
from lib.prebuilt_updater import format_bytes

from .storage import load_or_fetch_distribution_payload, upload_distribution_to_gcs
from .constants import (
    BRANCH_COMPARE,
    BRANCH_EMU_MAIN_DEV,
    BRANCH_EMU_MAIN_NEXT,
    BRANCH_STUDIO_MAIN,
    DEFAULT_DIST_CACHE_DIR,
    DEFAULT_DIST_GCS_BUCKET,
    DEFAULT_DIST_GCS_HTML_OBJECT,
    DEFAULT_HISTORY_LIMIT,
    PLATFORM_LINUX_X64,
    VARIANT_SDK,
)
from .html_renderer import render_distribution_html

_ROWS_SPEC: tuple[tuple[str, str, str], ...] = (
    ("linux_x64", "sdk", "Linux x64 (SDK)"),
    ("linux_x64", "g3", "Linux x64 (G3 Internal)"),
    ("linux_aarch64", "sdk", "Linux ARM64"),
    ("mac_aarch64", "sdk", "macOS ARM64"),
    ("mac_x64", "sdk", "macOS x64"),
    ("windows_x64", "sdk", "Windows x64"),
)


def _format_signed_delta(diff_bytes: int | None, base_bytes: int | None) -> str:
    if diff_bytes is None or not base_bytes:
        return "—"
    sign = "+" if diff_bytes > 0 else ("-" if diff_bytes < 0 else "")
    pct = (diff_bytes / base_bytes) * 100.0
    pct_sign = "+" if pct > 0 else ""
    return f"{sign}{format_bytes(abs(diff_bytes))} ({pct_sign}{pct:.1f}%)"


def _get_variant_obj(
    payload: dict[str, Any], branch: str, platform: str, variant: str
) -> dict[str, Any] | None:
    b_obj = payload.get("branches", {}).get(branch, {})
    p_obj = b_obj.get("platforms", {}).get(platform, {})
    if p_obj.get("status") != "ready":
        return None
    variants = p_obj.get("variants", {})
    candidate = variants.get(variant)
    if candidate is None and variant == VARIANT_SDK and variants:
        candidate = variants.get(VARIANT_SDK) or next(
            iter(variants.values()), None
        )
    if not isinstance(candidate, dict) or candidate.get("status") != "ready":
        return None
    return candidate


def _build_compare_rows(
    payload: dict[str, Any], filtered_specs: list[tuple[str, str, str]]
) -> tuple[list[dict[str, Any]], str]:
    records: list[dict[str, Any]] = []
    table_rows: list[list[str]] = []
    for plat_id, var_id, label in filtered_specs:
        dev_v = _get_variant_obj(payload, BRANCH_EMU_MAIN_DEV, plat_id, var_id)
        next_v = _get_variant_obj(payload, BRANCH_EMU_MAIN_NEXT, plat_id, var_id)
        studio_v = (
            _get_variant_obj(payload, BRANCH_STUDIO_MAIN, plat_id, var_id)
            if var_id == VARIANT_SDK
            else None
        )
        dev_bytes = int(dev_v["zip_bytes"]) if dev_v else None
        next_bytes = int(next_v["zip_bytes"]) if next_v else None
        studio_bytes = int(studio_v["zip_bytes"]) if studio_v else None
        diff = (
            next_bytes - dev_bytes
            if (next_bytes is not None and dev_bytes is not None)
            else None
        )
        records.append(
            {
                "platform": plat_id,
                "variant": var_id,
                "label": label,
                "emu_main_dev_zip_bytes": dev_bytes,
                "emu_main_dev_build_id": dev_v.get("build_id") if dev_v else None,
                "emu_main_next_zip_bytes": next_bytes,
                "emu_main_next_build_id": next_v.get("build_id") if next_v else None,
                "delta_bytes": diff,
                "delta_formatted": _format_signed_delta(diff, dev_bytes),
                "studio_main_zip_bytes": studio_bytes,
                "studio_main_build_id": studio_v.get("build_id") if studio_v else None,
            }
        )
        table_rows.append(
            [
                label,
                f"{format_bytes(dev_bytes)} (#{dev_v['build_id']})"
                if dev_bytes and dev_v
                else "Not Built",
                f"{format_bytes(next_bytes)} (#{next_v['build_id']})"
                if next_bytes and next_v
                else "Not Built",
                _format_signed_delta(diff, dev_bytes),
                f"{format_bytes(studio_bytes)} (#{studio_v['build_id']})"
                if studio_bytes and studio_v
                else ("—" if var_id != VARIANT_SDK else "Not Built"),
            ]
        )
    md_table = format_markdown_table(
        [
            "Platform / Variant",
            "emu-main-dev",
            "emu-main-next",
            "Delta (next vs dev)",
            "studio-main (Device Hub)",
        ],
        table_rows,
    )
    return records, md_table


def _build_branch_rows(
    payload: dict[str, Any], branch: str, filtered_specs: list[tuple[str, str, str]]
) -> tuple[list[dict[str, Any]], str]:
    records: list[dict[str, Any]] = []
    table_rows: list[list[str]] = []
    for plat_id, var_id, label in filtered_specs:
        v_obj = _get_variant_obj(payload, branch, plat_id, var_id)
        if not v_obj:
            continue
        zip_b = int(v_obj["zip_bytes"])
        uncomp_b = int(v_obj["uncompressed_sum"])
        prev_b = v_obj.get("prev_zip_bytes")
        diff_prev = (zip_b - int(prev_b)) if prev_b else None
        row_label = (
            label.replace(" (SDK)", " (Device Hub Pack)")
            if branch == BRANCH_STUDIO_MAIN
            else label
        )
        records.append(
            {
                "branch": branch,
                "platform": plat_id,
                "variant": var_id,
                "label": row_label,
                "build_id": v_obj.get("build_id"),
                "zip_name": v_obj.get("zip_name"),
                "zip_bytes": zip_b,
                "uncompressed_bytes": uncomp_b,
                "file_count": int(v_obj.get("file_count", 0)),
                "delta_prev_bytes": diff_prev,
            }
        )
        table_rows.append(
            [
                row_label,
                str(v_obj.get("build_id", "-")),
                format_bytes(zip_b),
                format_bytes(uncomp_b),
                str(v_obj.get("file_count", 0)),
                _format_signed_delta(diff_prev, prev_b),
            ]
        )
    md_table = format_markdown_table(
        [
            "Platform / Variant",
            "Build ID",
            "Zip Size",
            "Extracted Size",
            "Files",
            "Delta vs Prev",
        ],
        table_rows,
    )
    return records, md_table


def run_sizes_cmd(args: argparse.Namespace) -> CommandResult[dict[str, Any]]:
    """Prints distribution zip sizes and branch deltas across platforms."""
    json_mode = bool(getattr(args, "json", False))
    try:
        summary_path = (
            Path(args.summary_json) if getattr(args, "summary_json", None) else None
        )
        gcs_bucket = getattr(args, "gcs_bucket", DEFAULT_DIST_GCS_BUCKET)
        payload, source_label = load_or_fetch_distribution_payload(
            summary_json=summary_path,
            from_gcs=bool(getattr(args, "from_gcs", False)),
            collect_live=bool(getattr(args, "collect", False)),
            only_branches=getattr(args, "only_branch", None),
            history_limit=getattr(args, "history_limit", DEFAULT_HISTORY_LIMIT),
            token=getattr(args, "token", None),
            gcs_bucket=gcs_bucket,
        )
        branch = getattr(args, "branch", BRANCH_COMPARE)
        platform_filter = getattr(args, "platform", None)
        variant_filter = getattr(args, "variant", None)
        filtered_specs = [
            (plat_id, var_id, label)
            for plat_id, var_id, label in _ROWS_SPEC
            if (not platform_filter or plat_id == platform_filter)
            and (not variant_filter or var_id == variant_filter)
        ]

        if branch == BRANCH_COMPARE:
            records, md_table = _build_compare_rows(payload, filtered_specs)
            summary_msg = (
                f"Compared distribution zip sizes across {len(records)} "
                f"platform variant(s) ({source_label})"
            )
        else:
            records, md_table = _build_branch_rows(payload, branch, filtered_specs)
            summary_msg = (
                f"Distribution zip sizes for {branch} "
                f"({len(records)} variant(s), {source_label})"
            )

        result: dict[str, Any] = {
            "status": "success",
            "action": "distribution sizes",
            "summary": summary_msg,
            "branch": branch,
            "source": source_label,
            "generated_at": payload.get("generated_at", ""),
            "records": records,
        }
        if not json_mode:
            result["markdown_table"] = md_table
        return print_result(result, json_mode=json_mode, is_error=False)
    except EmuCliError:
        raise
    except Exception as exc:  # pylint: disable=broad-except
        return print_result(
            {
                "status": "error",
                "action": "distribution sizes",
                "summary": f"Failed to load distribution sizes: {exc}",
                "error_message": str(exc),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )


def run_files_cmd(args: argparse.Namespace) -> CommandResult[dict[str, Any]]:
    """Lists the largest files inside a distribution zip."""
    json_mode = bool(getattr(args, "json", False))
    try:
        summary_path = (
            Path(args.summary_json) if getattr(args, "summary_json", None) else None
        )
        payload, source_label = load_or_fetch_distribution_payload(
            summary_json=summary_path,
            from_gcs=bool(getattr(args, "from_gcs", False)),
            collect_live=bool(getattr(args, "collect", False)),
            token=getattr(args, "token", None),
        )
        branch = getattr(args, "branch", BRANCH_EMU_MAIN_NEXT)
        platform = getattr(args, "platform", PLATFORM_LINUX_X64)
        variant = getattr(args, "variant", VARIANT_SDK)
        path_prefix = (getattr(args, "path", None) or "").strip()
        top_n = max(1, int(getattr(args, "top", 25)))

        v_obj = _get_variant_obj(payload, branch, platform, variant)
        if not v_obj:
            raise ValueError(
                f"Platform '{platform}' variant '{variant}' is not available on branch '{branch}'."
            )

        all_files = v_obj.get("files", [])
        matched_files = (
            [f for f in all_files if f["p"].startswith(path_prefix)]
            if path_prefix
            else list(all_files)
        )
        matched_files.sort(key=lambda item: item["c"], reverse=True)
        top_files = matched_files[:top_n]
        total_comp = int(v_obj.get("compressed_sum", 0))

        table_rows = []
        file_records = []
        for f in top_files:
            comp = int(f["c"])
            uncomp = int(f["u"])
            pct = (comp / total_comp * 100.0) if total_comp > 0 else 0.0
            file_records.append(
                {
                    "path": f["p"],
                    "compressed_bytes": comp,
                    "uncompressed_bytes": uncomp,
                    "share_percent": round(pct, 2),
                }
            )
            table_rows.append(
                [f["p"], format_bytes(comp), format_bytes(uncomp), f"{pct:.1f}%"]
            )

        md_table = format_markdown_table(
            ["File Path", "Compressed", "Uncompressed", "% of Zip"],
            table_rows,
        )
        result: dict[str, Any] = {
            "status": "success",
            "action": "distribution files",
            "summary": (
                f"Listed top {len(file_records)} file(s) in {v_obj.get('zip_name')} "
                f"({branch} {platform} {variant})"
            ),
            "branch": branch,
            "platform": platform,
            "variant": variant,
            "build_id": v_obj.get("build_id"),
            "zip_name": v_obj.get("zip_name"),
            "zip_bytes": int(v_obj.get("zip_bytes", 0)),
            "source": source_label,
            "files": file_records,
        }
        if not json_mode:
            result["markdown_table"] = md_table
        return print_result(result, json_mode=json_mode, is_error=False)
    except EmuCliError:
        raise
    except Exception as exc:  # pylint: disable=broad-except
        return print_result(
            {
                "status": "error",
                "action": "distribution files",
                "summary": f"Failed to list files in distribution zip: {exc}",
                "error_message": str(exc),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )


def run_publish_cmd(args: argparse.Namespace) -> CommandResult[dict[str, Any]]:
    """Renders go/aemu-distribution HTML (with shared sidebar) and optionally uploads."""
    json_mode = bool(getattr(args, "json", False))
    try:
        summary_path = (
            Path(args.summary_json) if getattr(args, "summary_json", None) else None
        )
        gcs_bucket = getattr(args, "gcs_bucket", DEFAULT_DIST_GCS_BUCKET)
        payload, source_label = load_or_fetch_distribution_payload(
            summary_json=summary_path,
            from_gcs=bool(getattr(args, "from_gcs", False)),
            collect_live=bool(getattr(args, "collect", False)),
            only_branches=getattr(args, "only_branch", None),
            history_limit=getattr(args, "history_limit", DEFAULT_HISTORY_LIMIT),
            token=getattr(args, "token", None),
            gcs_bucket=gcs_bucket,
        )
        html = render_distribution_html(payload)

        out_arg = getattr(args, "output", None)
        if out_arg:
            out_path = Path(out_arg).expanduser().resolve()
        else:
            DEFAULT_DIST_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            out_path = DEFAULT_DIST_CACHE_DIR / "aemu-distribution-generated.html"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(html, encoding="utf-8")

        uploaded_uris: list[str] = []
        if getattr(args, "upload_gcs", False):
            uploaded_uris = upload_distribution_to_gcs(
                html_text=html,
                payload=payload,
                upload_summary_and_history=bool(getattr(args, "collect", False)),
                bucket=getattr(args, "gcs_bucket", DEFAULT_DIST_GCS_BUCKET),
                html_object=getattr(args, "gcs_object", DEFAULT_DIST_GCS_HTML_OBJECT),
                token=getattr(args, "token", None),
            )

        return print_result(
            {
                "status": "success",
                "action": "distribution publish",
                "summary": f"Published go/aemu-distribution HTML ({len(html):,} bytes)",
                "output_path": str(out_path),
                "bytes_written": len(html),
                "source": source_label,
                "uploaded_uris": uploaded_uris,
            },
            json_mode=json_mode,
            is_error=False,
        )
    except EmuCliError:
        raise
    except Exception as exc:  # pylint: disable=broad-except
        return print_result(
            {
                "status": "error",
                "action": "distribution publish",
                "summary": f"Failed to publish go/aemu-distribution HTML: {exc}",
                "error_message": str(exc),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )
