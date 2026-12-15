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

"""Collects and caches distribution zip sizes from Android Build."""

from __future__ import annotations

from collections.abc import Sequence
import concurrent.futures
import json
import logging
from pathlib import Path
import tempfile
from typing import Any

from core.errors import ExecutionError
from lib.dashboard_sidebar import SIDEBAR_NAV_PAGES, utc_now_z
from lib.prebuilt_updater import fetch_ab_artifact, log_progress

from .constants import (
    BRANCH_SPECS,
    DEFAULT_DIST_CACHE_DIR,
    DEFAULT_HISTORY_LIMIT,
    PLATFORMS_ORDER,
    VARIANT_SDK,
)
from .zip_inspector import (
    AbRestQueryClient,
    _extract_inner_zip_size_from_cd,
    _find_cd_offset_and_size,
    inspect_zip_archive,
)

LOGGER = logging.getLogger(__name__)

__all__ = [
    "AbRestQueryClient",
    "_extract_inner_zip_size_from_cd",
    "_find_cd_offset_and_size",
    "collect_distribution_payload",
    "inspect_zip_archive",
]


def _find_variant_zip(
    zips: list[dict[str, Any]], zip_prefix: str
) -> dict[str, Any] | None:
    for z in zips:
        name = z["name"]
        if not name.startswith(zip_prefix):
            continue
        if "symbols" in name or "breakpad" in name:
            continue
        return z
    return None


def _build_pending_variant(
    v_spec: dict[str, Any], target: str, message: str
) -> dict[str, Any]:
    return {
        "status": "pending",
        "label": v_spec["label"],
        "pill": v_spec.get("pill", ""),
        "target": target,
        "message": message,
    }


def _build_ready_variant(
    *,
    v_spec: dict[str, Any],
    target: str,
    latest_bid: str,
    completed_at: str,
    zip_name: str,
    zip_bytes: int,
    files: list[dict[str, Any]],
    compressed_sum: int,
    uncompressed_sum: int,
    history_newest_first: list[dict[str, Any]],
    siblings: list[dict[str, Any]],
    outer_zip: str | None = None,
) -> dict[str, Any]:
    history_chronological = list(reversed(history_newest_first))
    prev_zip_bytes = (
        history_newest_first[1]["size"]
        if len(history_newest_first) > 1
        else None
    )
    first_zip_bytes = (
        history_chronological[0]["size"]
        if history_chronological
        else zip_bytes
    )
    artifact_url = (
        f"https://android-build.corp.google.com/builds/submitted/"
        f"{latest_bid}/{target}/latest"
    )
    heading = (
        f"{v_spec['label']} ({zip_name})"
        if outer_zip
        else f"{v_spec['label']} Distribution Zip ({zip_name})"
    )
    summary_badge = f"{target} • {outer_zip}" if outer_zip else target
    record: dict[str, Any] = {
        "status": "ready",
        "label": v_spec["label"],
        "pill": v_spec.get("pill", ""),
        "target": target,
        "build_id": latest_bid,
        "completed_at": completed_at,
        "zip_name": zip_name,
        "zip_bytes": zip_bytes,
        "compressed_sum": compressed_sum,
        "uncompressed_sum": uncompressed_sum,
        "file_count": len(files),
        "prev_zip_bytes": prev_zip_bytes,
        "first_zip_bytes": first_zip_bytes,
        "history": history_chronological,
        "sibling_zips": siblings,
        "trust": {
            "heading": heading,
            "stage_badge": f"go/ab/{latest_bid}",
            "summary_badge": summary_badge,
            "command": v_spec.get("command", ""),
            "notes": v_spec.get("notes", []),
            "artifact_url": artifact_url,
        },
        "files": files,
    }
    if outer_zip:
        record["outer_zip"] = outer_zip
    return record


def _get_build_zips(
    ab_client: AbRestQueryClient,
    artifacts_cache: dict[tuple[str, str], list[dict[str, Any]]],
    bid: str,
    target: str,
) -> list[dict[str, Any]]:
    art_key = (bid, target)
    if art_key in artifacts_cache:
        return artifacts_cache[art_key]
    try:
        artifacts_cache[art_key] = ab_client.list_zip_artifacts(bid, target)
    except (ExecutionError, OSError, RuntimeError) as exc:
        LOGGER.warning(
            "Failed to list zip artifacts for go/ab/%s (%s): %s",
            bid,
            target,
            exc,
        )
        artifacts_cache[art_key] = []
    return artifacts_cache[art_key]


def _download_and_inspect_zip(
    *,
    latest_bid: str,
    target: str,
    artifact: str,
    token: str | None,
    inner_entry: str | None = None,
) -> tuple[list[dict[str, Any]], int, int, int]:
    prefix = "emu_dist_inner_" if inner_entry else "emu_dist_zip_"
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        err = fetch_ab_artifact(
            build_number=latest_bid,
            ab_target=target,
            artifact=artifact,
            out_dir=tmp_dir,
            zip_entries=[inner_entry] if inner_entry else None,
            token=token,
        )
        target_name = inner_entry or artifact
        dl_zip = tmp_dir / target_name
        if err or not dl_zip.is_file():
            detail = err or "artifact file was not written by fetch_ab_artifact"
            raise RuntimeError(
                f"Failed to fetch '{target_name}' from go/ab/{latest_bid} "
                f"({target}): {detail}. Check Android Build access ('gcert') "
                "and verify the artifact exists on the build."
            )
        actual_bytes = dl_zip.stat().st_size
        files, comp_sum, uncomp_sum = inspect_zip_archive(dl_zip)
        return files, comp_sum, uncomp_sum, actual_bytes


def _collect_inner_zip_variant(
    ab_client: AbRestQueryClient,
    ab_branch: str,
    v_spec: dict[str, Any],
    builds: list[dict[str, Any]],
    artifacts_cache: dict[tuple[str, str], list[dict[str, Any]]],
    token: str | None,
) -> dict[str, Any]:
    target = v_spec["target"]
    outer_zip = v_spec["outer_zip"]
    inner_entry = v_spec["inner_zip_entry"]

    def _fetch_one(b: dict[str, Any]) -> dict[str, Any] | None:
        bid = str(b["buildId"])
        sz = ab_client.get_inner_zip_size_via_range(
            bid, target, outer_zip, inner_entry
        )
        if sz is None:
            return None
        return {
            "bid": bid,
            "size": int(sz),
            "zip_name": inner_entry,
            "completed_at": str(b.get("completionTimestamp", "")),
            "build_info": b,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        mapped = [res for res in executor.map(_fetch_one, builds) if res]

    if not mapped:
        return _build_pending_variant(
            v_spec,
            target,
            (
                f"No green build with '{inner_entry}' inside '{outer_zip}' "
                f"found on {ab_branch} ({target})."
            ),
        )

    latest_res = mapped[0]
    latest_bid = latest_res["bid"]
    latest_zip_bytes = latest_res["size"]
    completed_at = latest_res["completed_at"]
    history_newest_first = [
        {
            "bid": res["bid"],
            "size": res["size"],
            "zip_name": res["zip_name"],
            "completed_at": res["completed_at"],
        }
        for res in mapped
    ]
    latest_siblings = list(
        _get_build_zips(ab_client, artifacts_cache, latest_bid, target)
    )
    files, comp_sum, uncomp_sum, actual_bytes = _download_and_inspect_zip(
        latest_bid=latest_bid,
        target=target,
        artifact=outer_zip,
        token=token,
        inner_entry=inner_entry,
    )
    if actual_bytes > 0:
        latest_zip_bytes = actual_bytes
        history_newest_first[0]["size"] = actual_bytes

    return _build_ready_variant(
        v_spec=v_spec,
        target=target,
        latest_bid=latest_bid,
        completed_at=completed_at,
        zip_name=inner_entry,
        zip_bytes=latest_zip_bytes,
        files=files,
        compressed_sum=comp_sum,
        uncompressed_sum=uncomp_sum,
        history_newest_first=history_newest_first,
        siblings=latest_siblings,
        outer_zip=outer_zip,
    )


def _collect_variant(
    ab_client: AbRestQueryClient,
    ab_branch: str,
    v_spec: dict[str, Any],
    history_limit: int,
    builds_cache: dict[tuple[str, str], list[dict[str, Any]]],
    artifacts_cache: dict[tuple[str, str], list[dict[str, Any]]],
    token: str | None,
) -> dict[str, Any]:
    target = v_spec["target"]
    cache_key = (ab_branch, target)
    if cache_key not in builds_cache:
        log_progress(
            f"  🔍 Querying last {history_limit} green builds on {ab_branch} ({target})..."
        )
        builds_cache[cache_key] = ab_client.list_green_builds(
            ab_branch, target, history_limit
        )

    builds = builds_cache[cache_key]
    if v_spec.get("inner_zip_entry"):
        return _collect_inner_zip_variant(
            ab_client=ab_client,
            ab_branch=ab_branch,
            v_spec=v_spec,
            builds=builds,
            artifacts_cache=artifacts_cache,
            token=token,
        )

    zip_prefix = v_spec["zip_prefix"]
    history_newest_first: list[dict[str, Any]] = []
    latest_build_info: dict[str, Any] | None = None
    latest_zip_entry: dict[str, Any] | None = None
    latest_siblings: list[dict[str, Any]] = []

    for b in builds:
        bid = str(b["buildId"])
        zips = _get_build_zips(ab_client, artifacts_cache, bid, target)
        matched = _find_variant_zip(zips, zip_prefix)
        if not matched:
            continue
        history_newest_first.append(
            {
                "bid": bid,
                "size": int(matched["size"]),
                "zip_name": matched["name"],
                "completed_at": str(b.get("completionTimestamp", "")),
            }
        )
        if latest_build_info is None:
            latest_build_info = b
            latest_zip_entry = matched
            latest_siblings = zips

    if latest_build_info is None or latest_zip_entry is None:
        return _build_pending_variant(
            v_spec,
            target,
            f"No green build with '{zip_prefix}*.zip' found on {ab_branch} ({target}).",
        )

    latest_bid = str(latest_build_info["buildId"])
    latest_zip_name = latest_zip_entry["name"]
    latest_zip_bytes = int(latest_zip_entry["size"])
    completed_at = str(latest_build_info.get("completionTimestamp", ""))
    files, comp_sum, uncomp_sum, _ = _download_and_inspect_zip(
        latest_bid=latest_bid,
        target=target,
        artifact=latest_zip_name,
        token=token,
    )
    return _build_ready_variant(
        v_spec=v_spec,
        target=target,
        latest_bid=latest_bid,
        completed_at=completed_at,
        zip_name=latest_zip_name,
        zip_bytes=latest_zip_bytes,
        files=files,
        compressed_sum=comp_sum,
        uncompressed_sum=uncomp_sum,
        history_newest_first=history_newest_first,
        siblings=latest_siblings,
    )


def _collect_platform(
    *,
    ab_client: AbRestQueryClient,
    branch_key: str,
    ab_branch: str,
    p_item: dict[str, Any],
    p_spec: dict[str, Any],
    history_limit: int,
    builds_cache: dict[tuple[str, str], list[dict[str, Any]]],
    artifacts_cache: dict[tuple[str, str], list[dict[str, Any]]],
    token: str | None,
) -> dict[str, Any]:
    if p_spec.get("status") != "ready":
        return dict(p_spec)
    variants_out = {
        v_key: _collect_variant(
            ab_client=ab_client,
            ab_branch=ab_branch,
            v_spec=v_spec,
            history_limit=history_limit,
            builds_cache=builds_cache,
            artifacts_cache=artifacts_cache,
            token=token,
        )
        for v_key, v_spec in p_spec["variants"].items()
    }
    sdk_var = variants_out.get(VARIANT_SDK) or next(
        iter(variants_out.values()), {}
    )
    if sdk_var.get("status") != "ready":
        return {
            "status": "pending",
            "title": f"{p_item['label']} Pending on {branch_key}",
            "message": sdk_var.get("message", "No green build found."),
        }
    return {
        "status": "ready",
        "build_id": sdk_var["build_id"],
        "target": sdk_var["target"],
        "completed_at": sdk_var["completed_at"],
        "zip_bytes": sdk_var["zip_bytes"],
        "variants": variants_out,
    }


def collect_distribution_payload(
    history_limit: int = DEFAULT_HISTORY_LIMIT,
    token: str | None = None,
    cache_dir: Path = DEFAULT_DIST_CACHE_DIR,
    only_branches: Sequence[str] | None = None,
    base_payload: dict[str, Any] | None = None,
    ab_client: AbRestQueryClient | None = None,
) -> dict[str, Any]:
    """Collects distribution zip sizes across branches and platforms from go/ab."""
    client = ab_client or AbRestQueryClient(token=token)
    builds_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
    artifacts_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
    branches_out: dict[str, Any] = {}
    if base_payload and isinstance(base_payload.get("branches"), dict):
        branches_out.update(base_payload["branches"])
    branch_filter = set(only_branches) if only_branches else None

    for branch_key, b_spec in BRANCH_SPECS.items():
        if branch_filter and branch_key not in branch_filter:
            continue
        ab_branch = b_spec["ab_branch"]
        platforms_out = {
            p_item["id"]: _collect_platform(
                ab_client=client,
                branch_key=branch_key,
                ab_branch=ab_branch,
                p_item=p_item,
                p_spec=b_spec["platforms"].get(p_item["id"], {"status": "pending"}),
                history_limit=history_limit,
                builds_cache=builds_cache,
                artifacts_cache=artifacts_cache,
                token=token,
            )
            for p_item in PLATFORMS_ORDER
        }
        branches_out[branch_key] = {
            "label": b_spec["label"],
            "sublabel": b_spec["sublabel"],
            "ab_branch": ab_branch,
            "build_system": b_spec["build_system"],
            "platforms": platforms_out,
        }

    payload = {
        "generated_at": utc_now_z(),
        "current_page": "distribution",
        "nav_pages": list(SIDEBAR_NAV_PAGES),
        "platforms_order": PLATFORMS_ORDER,
        "branches": branches_out,
    }
    cache_dir.mkdir(parents=True, exist_ok=True)
    summary_path = cache_dir / "dist_size_summary.json"
    summary_path.write_text(
        json.dumps(payload, separators=(",", ":")), encoding="utf-8"
    )
    return payload
