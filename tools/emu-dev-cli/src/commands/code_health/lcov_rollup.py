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

"""Directory aggregation and historical rollup helpers for parsed LCOV data."""

from __future__ import annotations

from typing import Any

from .lcov_parser import compute_coverage_pct, is_generated_code_path


def _filter_files_by_path(
    files: list[dict[str, Any]], path_filter: str
) -> tuple[list[dict[str, Any]], str]:
    cleaned = path_filter.strip().strip("/")
    if not cleaned:
        return files, ""

    exact_or_prefix = [
        f
        for f in files
        if f["p"] == cleaned or f["p"].startswith(cleaned + "/")
    ]
    if exact_or_prefix:
        return exact_or_prefix, cleaned

    lower_q = cleaned.lower()
    sub_matches = [f for f in files if lower_q in f["p"].lower()]
    return sub_matches, ""


def aggregate_coverage(
    files: list[dict[str, Any]],
    path_filter: str = "",
    depth: int = 1,
    list_files: bool = False,
    include_generated: bool = False,
) -> dict[str, Any]:
    """Aggregates coverage totals and rolls up child directory/file entries."""
    all_matched, prefix_base = _filter_files_by_path(files, path_filter)
    if include_generated:
        matched_files = all_matched
        excluded_gen_count = 0
    else:
        non_gen = [
            f
            for f in all_matched
            if not (f.get("gen") or is_generated_code_path(f["p"]))
        ]
        if non_gen or not all_matched:
            matched_files = non_gen
            excluded_gen_count = len(all_matched) - len(non_gen)
        else:
            matched_files = all_matched
            excluded_gen_count = 0

    tot_lh = sum(f["lh"] for f in matched_files)
    tot_lf = sum(f["lf"] for f in matched_files)
    tot_brh = sum(f["brh"] for f in matched_files)
    tot_brf = sum(f["brf"] for f in matched_files)
    tot_fnh = sum(f["fnh"] for f in matched_files)
    tot_fnf = sum(f["fnf"] for f in matched_files)

    summary_stats = {
        "file_count": len(matched_files),
        "generated_files_excluded": excluded_gen_count,
        "lh": tot_lh,
        "lf": tot_lf,
        "line_pct": compute_coverage_pct(tot_lh, tot_lf),
        "brh": tot_brh,
        "brf": tot_brf,
        "branch_pct": compute_coverage_pct(tot_brh, tot_brf),
        "fnh": tot_fnh,
        "fnf": tot_fnf,
        "func_pct": compute_coverage_pct(tot_fnh, tot_fnf),
    }

    if depth <= 0 and not list_files:
        return {"summary_stats": summary_stats, "entries": []}

    single_exact_file = (
        len(matched_files) == 1 and matched_files[0]["p"] == prefix_base
    )
    if list_files or single_exact_file:
        entries = [
            {
                "path": f["p"],
                "type": "file",
                "file_count": 1,
                "lh": f["lh"],
                "lf": f["lf"],
                "line_pct": compute_coverage_pct(f["lh"], f["lf"]),
                "brh": f["brh"],
                "brf": f["brf"],
                "branch_pct": compute_coverage_pct(f["brh"], f["brf"]),
                "fnh": f["fnh"],
                "fnf": f["fnf"],
                "func_pct": compute_coverage_pct(f["fnh"], f["fnf"]),
            }
            for f in matched_files
        ]
        return {"summary_stats": summary_stats, "entries": entries}

    buckets: dict[str, dict[str, Any]] = {}
    for f in matched_files:
        rel = f["p"]
        if prefix_base and rel.startswith(prefix_base + "/"):
            rel = rel[len(prefix_base) + 1 :]
        parts = rel.split("/")
        group_parts = parts[: max(1, depth)]
        is_file_leaf = len(parts) <= max(1, depth)
        rel_key = "/".join(group_parts)
        full_key = f"{prefix_base}/{rel_key}" if prefix_base else rel_key

        bucket = buckets.get(full_key)
        if bucket is None:
            bucket = {
                "path": full_key,
                "type": "file" if is_file_leaf else "dir",
                "file_count": 0,
                "lh": 0,
                "lf": 0,
                "brh": 0,
                "brf": 0,
                "fnh": 0,
                "fnf": 0,
            }
            buckets[full_key] = bucket

        if not is_file_leaf:
            bucket["type"] = "dir"
        bucket["file_count"] += 1
        bucket["lh"] += f["lh"]
        bucket["lf"] += f["lf"]
        bucket["brh"] += f["brh"]
        bucket["brf"] += f["brf"]
        bucket["fnh"] += f["fnh"]
        bucket["fnf"] += f["fnf"]

    entries: list[dict[str, Any]] = []
    for bucket in buckets.values():
        bucket["line_pct"] = compute_coverage_pct(bucket["lh"], bucket["lf"])
        bucket["branch_pct"] = compute_coverage_pct(bucket["brh"], bucket["brf"])
        bucket["func_pct"] = compute_coverage_pct(bucket["fnh"], bucket["fnf"])
        entries.append(bucket)

    return {"summary_stats": summary_stats, "entries": entries}


def _compute_single_bucket(file_list: list[dict[str, Any]]) -> dict[str, Any]:
    lh = sum(f["lh"] for f in file_list)
    lf = sum(f["lf"] for f in file_list)
    brh = sum(f["brh"] for f in file_list)
    brf = sum(f["brf"] for f in file_list)
    fnh = sum(f["fnh"] for f in file_list)
    fnf = sum(f["fnf"] for f in file_list)
    return {
        "files": len(file_list),
        "lh": lh,
        "lf": lf,
        "line_pct": compute_coverage_pct(lh, lf),
        "brh": brh,
        "brf": brf,
        "branch_pct": compute_coverage_pct(brh, brf),
        "fnh": fnh,
        "fnf": fnf,
        "func_pct": compute_coverage_pct(fnh, fnf),
    }


def _compute_bucket_stats(file_list: list[dict[str, Any]]) -> dict[str, Any]:
    hand_files = [
        f
        for f in file_list
        if not (f.get("gen") or is_generated_code_path(f["p"]))
    ]
    return {
        "hand": _compute_single_bucket(hand_files),
        "all": _compute_single_bucket(file_list),
    }


def summarize_lcov_for_history(
    files: list[dict[str, Any]], build_id: str, completed_at: str = ""
) -> dict[str, Any]:
    """Summarizes a parsed LCOV file list into a compact historical trend record."""
    overall = _compute_bucket_stats(files)
    by_dir: dict[str, list[dict[str, Any]]] = {}
    for f in files:
        top_dir = f["p"].split("/", 1)[0]
        by_dir.setdefault(top_dir, []).append(f)

    dirs_stats = {
        d: _compute_bucket_stats(d_files)
        for d, d_files in sorted(by_dir.items())
    }
    return {
        "build_id": str(build_id),
        "completed_at": completed_at,
        **overall,
        "dirs": dirs_stats,
    }
