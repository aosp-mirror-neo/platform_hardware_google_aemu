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

"""Historical go/ab coverage sampling and GCS history cache helpers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
from pathlib import Path
import tempfile
from typing import Any
import urllib.error

from core.errors import AuthError, EmuCliError
from lib.dashboard_ab import AbRestQueryClient, normalize_ab_timestamp
from lib.dashboard_sidebar import (
    download_gcs_object,
    upload_gcs_object,
    utc_now_z,
)
from lib.prebuilt_updater import fetch_ab_artifact

from .constants import (
    COVERAGE_ARTIFACT_NAME,
    DEFAULT_CACHE_DIR,
    DEFAULT_EMU_BRANCH,
    DEFAULT_EMU_MACOS_TARGET,
    DEFAULT_EMU_TARGET,
    DEFAULT_GCS_BUCKET,
    DEFAULT_GCS_HISTORY_OBJECT,
    DEFAULT_GCS_MACOS_HISTORY_OBJECT,
    DEFAULT_HISTORY_LIMIT,
    MIN_EMU_COVERAGE_BUILD_ID,
    MIN_EMU_MACOS_COVERAGE_BUILD_ID,
)
from .lcov_parser import normalize_emu_path, parse_lcov
from .lcov_rollup import summarize_lcov_for_history

LOGGER = logging.getLogger(__name__)


def _ab_completion_time(
    build_id: str,
    target: str,
    token: str | None = None,
    *,
    ab_client: AbRestQueryClient | None = None,
) -> str:
    """Returns the go/ab completion timestamp for a build, or '' if unavailable."""
    client = ab_client or AbRestQueryClient(token=token)
    try:
        return client.get_build_completion_time(build_id, target)
    except AuthError:
        raise
    except (EmuCliError, OSError, ValueError) as exc:
        LOGGER.warning(
            "Could not fetch completion timestamp for go/ab/%s (%s): %s",
            build_id,
            target,
            exc,
        )
        return ""


def _list_green_emu_builds(
    branch: str = DEFAULT_EMU_BRANCH,
    target: str = DEFAULT_EMU_TARGET,
    min_build_id: int = MIN_EMU_COVERAGE_BUILD_ID,
    max_results: int = 120,
    token: str | None = None,
    max_pages: int = 1,
    *,
    ab_client: AbRestQueryClient | None = None,
) -> list[dict[str, Any]]:
    """Lists green postsubmit builds with buildId >= min_build_id (oldest first)."""
    client = ab_client or AbRestQueryClient(token=token)
    raw_builds = client.list_green_builds(
        branch,
        target,
        min_build_id=min_build_id,
        max_pages=max_pages,
        page_size=max(max_results, 100),
    )
    builds = [
        {
            "build_id": str(b["buildId"]),
            "completed_at": normalize_ab_timestamp(
                b.get("completionTimestamp") or b.get("creationTimestamp")
            ),
        }
        for b in raw_builds
    ]
    builds.sort(key=lambda item: int(item["build_id"]))
    return builds


def _select_representative_builds(
    builds: list[dict[str, Any]], limit: int = DEFAULT_HISTORY_LIMIT
) -> list[dict[str, Any]]:
    """Selects up to `limit` builds: recent consecutive plus evenly spaced earlier builds."""
    if limit <= 0 or len(builds) <= limit:
        return list(builds)
    recent_count = max(1, limit // 2)
    older_count = limit - recent_count
    recent_pool = builds[-recent_count:]
    if older_count <= 0:
        return list(recent_pool)
    older_pool = builds[:-recent_count]
    if older_count == 1:
        return [older_pool[0], *recent_pool]
    seen_idx: set[int] = set()
    sampled_older: list[dict[str, Any]] = []
    for i in range(older_count):
        idx = round(i * (len(older_pool) - 1) / (older_count - 1))
        if idx in seen_idx:
            continue
        seen_idx.add(idx)
        sampled_older.append(older_pool[idx])
    return sampled_older + recent_pool


def _summarize_uncached_emu_build(
    build_id: str,
    completed_at: str,
    target: str = DEFAULT_EMU_TARGET,
    token: str | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> dict[str, Any] | None:
    """Downloads coverage_report.dat for a single build into a temp dir and summarizes it."""
    cached_lcov = (
        cache_dir / "lcov" / f"{build_id}_{target}_{COVERAGE_ARTIFACT_NAME}"
    )
    if cached_lcov.exists() and cached_lcov.stat().st_size > 0:
        files = parse_lcov(cached_lcov, normalize_emu_path)
        return summarize_lcov_for_history(
            files, build_id=build_id, completed_at=completed_at
        )

    with tempfile.TemporaryDirectory(
        prefix=f"emu-cov-hist-{build_id}-"
    ) as tmp_dir:
        tmp_path = Path(tmp_dir)
        err = fetch_ab_artifact(
            build_number=build_id,
            ab_target=target,
            artifact=COVERAGE_ARTIFACT_NAME,
            out_dir=tmp_path,
            token=token,
        )
        downloaded = tmp_path / COVERAGE_ARTIFACT_NAME
        if err or not downloaded.exists() or downloaded.stat().st_size == 0:
            LOGGER.warning(
                "Skipping historical coverage for go/ab/%s (%s): %s",
                build_id,
                target,
                err or "empty or missing coverage_report.dat",
            )
            return None
        files = parse_lcov(downloaded, normalize_emu_path)
        return summarize_lcov_for_history(
            files, build_id=build_id, completed_at=completed_at
        )


def _extract_builds_map(raw: Any) -> dict[str, dict[str, Any]]:
    if isinstance(raw, dict) and isinstance(raw.get("builds"), dict):
        return {
            str(k): v
            for k, v in raw["builds"].items()
            if isinstance(v, dict)
        }
    if not isinstance(raw, list):
        return {}
    return {
        str(item["build_id"]): item
        for item in raw
        if isinstance(item, dict) and item.get("build_id")
    }


def _load_local_history_cache(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        return _extract_builds_map(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        LOGGER.warning("Ignoring unreadable local history cache '%s': %s", path, exc)
        return {}


def _load_gcs_history_cache(
    *, gcs_object: str, bucket: str, token: str | None
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Returns (builds, read_ok); a missing object (HTTP 404) reads as empty."""
    try:
        gcs_bytes = download_gcs_object(
            gcs_object_name=gcs_object, bucket=bucket, token=token
        )
        builds = _extract_builds_map(json.loads(gcs_bytes.decode("utf-8"))) if gcs_bytes else {}
        return builds, True
    except (RuntimeError, OSError, ValueError) as exc:
        cause = exc.__cause__
        LOGGER.warning(
            "Could not seed coverage history from gs://%s/%s: %s",
            bucket,
            gcs_object,
            exc,
        )
        return {}, isinstance(cause, urllib.error.HTTPError) and cause.code == 404


def _drain_future_entries(
    fut_to_bid: dict[Any, str], target: str
) -> dict[str, dict[str, Any]]:
    fetched: dict[str, dict[str, Any]] = {}
    for fut in as_completed(fut_to_bid):
        bid = fut_to_bid[fut]
        entry = _collect_future_entry(fut, bid, target)
        if entry is not None:
            fetched[bid] = entry
    return fetched


def _fetch_missing_build_summaries(
    missing: list[dict[str, Any]],
    *,
    target: str,
    token: str | None,
    cache_dir: Path,
) -> dict[str, dict[str, Any]]:
    if not missing:
        return {}
    with ThreadPoolExecutor(max_workers=min(6, len(missing))) as pool:
        fut_to_bid = {
            pool.submit(
                _summarize_uncached_emu_build,
                b["build_id"],
                b.get("completed_at", ""),
                target,
                token,
                cache_dir,
            ): b["build_id"]
            for b in missing
        }
        return _drain_future_entries(fut_to_bid, target)


def _collect_future_entry(
    fut: Any, bid: str, target: str
) -> dict[str, Any] | None:
    try:
        return fut.result()
    except (EmuCliError, RuntimeError, OSError, ValueError) as exc:
        LOGGER.warning(
            "Failed summarizing historical coverage for go/ab/%s (%s): %s",
            bid,
            target,
            exc,
        )
        return None


def _persist_history_cache(
    *,
    history_map: dict[str, dict[str, Any]],
    branch: str,
    target: str,
    cache_path: Path,
    upload_gcs: bool,
    gcs_object: str,
    gcs_bucket: str,
    token: str | None,
) -> None:
    if not history_map:
        return
    cache_payload = {
        "updated_at": utc_now_z(),
        "branch": branch,
        "target": target,
        "builds": dict(
            sorted(
                history_map.items(),
                key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 0,
            )
        ),
    }
    serialized = json.dumps(cache_payload, separators=(",", ":")).encode("utf-8")
    try:
        cache_path.write_bytes(serialized)
    except OSError as exc:
        LOGGER.warning("Could not write local history cache '%s': %s", cache_path, exc)
    if upload_gcs:
        upload_gcs_object(
            data=serialized,
            gcs_object_name=gcs_object,
            content_type="application/json; charset=utf-8",
            bucket=gcs_bucket,
            token=token,
        )


def _merge_current_entry(
    history_map: dict[str, dict[str, Any]],
    current_entry: dict[str, Any] | None,
) -> None:
    if not current_entry or not current_entry.get("build_id"):
        return
    cid = str(current_entry["build_id"])
    if not cid.isdigit():
        return
    merged = dict(current_entry)
    existing = history_map.get(cid, {})
    if not merged.get("completed_at") and existing.get("completed_at"):
        merged["completed_at"] = existing["completed_at"]
    history_map[cid] = merged


def _fetch_green_builds_with_fallback(
    *,
    branch: str,
    target: str,
    min_build_id: int,
    token: str | None,
    has_cached_history: bool,
) -> list[dict[str, Any]]:
    try:
        return _list_green_emu_builds(
            branch=branch,
            target=target,
            min_build_id=min_build_id,
            token=token,
            max_pages=40,
        )
    except AuthError:
        raise
    except (EmuCliError, RuntimeError, OSError, ValueError) as exc:
        if not has_cached_history:
            raise
        LOGGER.warning(
            "Android Build history listing failed for %s (%s); using cached history: %s",
            branch,
            target,
            exc,
        )
        return []


def collect_emu_coverage_history(
    limit: int = DEFAULT_HISTORY_LIMIT,
    branch: str = DEFAULT_EMU_BRANCH,
    target: str = DEFAULT_EMU_TARGET,
    current_entry: dict[str, Any] | None = None,
    token: str | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    upload_gcs: bool = False,
    gcs_bucket: str = DEFAULT_GCS_BUCKET,
    gcs_history_object: str | None = None,
    min_build_id: int | None = None,
) -> list[dict[str, Any]]:
    """Collects and caches historical coverage summaries across green builds."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    is_macos = target == DEFAULT_EMU_MACOS_TARGET
    effective_min = (
        min_build_id
        if min_build_id is not None
        else (
            MIN_EMU_MACOS_COVERAGE_BUILD_ID
            if is_macos
            else MIN_EMU_COVERAGE_BUILD_ID
        )
    )
    effective_gcs_obj = gcs_history_object or (
        DEFAULT_GCS_MACOS_HISTORY_OBJECT
        if is_macos
        else DEFAULT_GCS_HISTORY_OBJECT
    )
    cache_path = cache_dir / (
        "emu_macos_coverage_history.json"
        if is_macos
        else "emu_coverage_history.json"
    )
    history_map = _load_local_history_cache(cache_path)
    gcs_read_ok = True
    if upload_gcs or not history_map:
        gcs_map, gcs_read_ok = _load_gcs_history_cache(
            gcs_object=effective_gcs_obj, bucket=gcs_bucket, token=token
        )
        history_map = {**gcs_map, **history_map}
    if upload_gcs and not gcs_read_ok:
        LOGGER.warning(
            "Skipping upload of gs://%s/%s: the published history could not be read.",
            gcs_bucket,
            effective_gcs_obj,
        )
    _merge_current_entry(history_map, current_entry)

    current_id = str((current_entry or {}).get("build_id", ""))
    newest_cached = max(
        (int(b) for b in history_map if str(b).isdigit() and str(b) != current_id),
        default=effective_min,
    )
    green_builds = _fetch_green_builds_with_fallback(
        branch=branch,
        target=target,
        min_build_id=max(effective_min, newest_cached),
        token=token,
        has_cached_history=bool(history_map),
    )

    by_id: dict[str, dict[str, Any]] = {
        bid: {"build_id": bid, "completed_at": entry.get("completed_at", "")}
        for bid, entry in history_map.items()
        if str(bid).isdigit() and int(bid) >= effective_min
    }
    for gb in green_builds:
        bid = str(gb["build_id"])
        completed = gb.get("completed_at") or by_id.get(bid, {}).get(
            "completed_at", ""
        )
        by_id[bid] = {"build_id": bid, "completed_at": completed}
        if bid in history_map and gb.get("completed_at"):
            history_map[bid]["completed_at"] = gb["completed_at"]

    all_candidates = sorted(
        by_id.values(), key=lambda item: int(item["build_id"])
    )
    selected = _select_representative_builds(all_candidates, limit=limit)
    missing = [b for b in selected if b["build_id"] not in history_map]
    history_map.update(
        _fetch_missing_build_summaries(
            missing, target=target, token=token, cache_dir=cache_dir
        )
    )
    _persist_history_cache(
        history_map=history_map,
        branch=branch,
        target=target,
        cache_path=cache_path,
        upload_gcs=upload_gcs and gcs_read_ok,
        gcs_object=effective_gcs_obj,
        gcs_bucket=gcs_bucket,
        token=token,
    )

    selected_ids = {b["build_id"] for b in selected}
    result = [
        history_map[bid]
        for bid in sorted(
            selected_ids, key=lambda x: int(x) if str(x).isdigit() else 0
        )
        if bid in history_map
    ]
    if not result and current_entry:
        return [current_entry]
    return result
