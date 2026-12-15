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

"""Local cache and GCS load/upload helpers for distribution payloads."""

from __future__ import annotations

from collections.abc import Sequence
import json
from pathlib import Path
from typing import Any

from lib.dashboard_sidebar import (
    SIDEBAR_NAV_PAGES,
    download_gcs_object,
    upload_gcs_object,
    utc_now_z,
)

from .collector import collect_distribution_payload
from .constants import (
    DEFAULT_DIST_CACHE_DIR,
    DEFAULT_DIST_GCS_BUCKET,
    DEFAULT_DIST_GCS_HISTORY_PREFIX,
    DEFAULT_DIST_GCS_HTML_OBJECT,
    DEFAULT_DIST_GCS_SUMMARY_OBJECT,
    DEFAULT_HISTORY_LIMIT,
)


_CACHE_RELOAD_HINT = "Delete it or pass --from-gcs to reload the published summary."


def _read_json_dict(path: Path, *, hint: str = "Fix the file and retry.") -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed JSON in '{path}': {exc}. {hint}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(
            f"Expected JSON object in '{path}', got {type(parsed).__name__}."
        )
    return parsed


def _download_summary_json(gcs_bucket: str, token: str | None) -> dict[str, Any]:
    """Downloads and validates the published dist_size_summary.json from GCS."""
    uri = f"gs://{gcs_bucket}/{DEFAULT_DIST_GCS_SUMMARY_OBJECT}"
    raw_bytes = download_gcs_object(
        gcs_object_name=DEFAULT_DIST_GCS_SUMMARY_OBJECT,
        bucket=gcs_bucket,
        token=token,
    )
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"Malformed JSON in {uri}: {exc}. Re-publish it with "
            "`emu-dev-cli distribution publish --collect --upload-gcs`."
        ) from exc
    if not isinstance(parsed, dict):
        raise ValueError(
            f"Expected JSON object in {uri}, got {type(parsed).__name__}."
        )
    return parsed


def _load_base_payload(
    *,
    summary_json: Path | None,
    from_gcs: bool,
    gcs_bucket: str,
    token: str | None,
    cache_dir: Path,
) -> dict[str, Any]:
    """Loads existing branch data to merge with `--collect --only-branch`.

    Falls back to the published GCS summary when no local cache exists, so a
    single-branch re-collect never drops the other branches.
    """
    if summary_json is not None:
        resolved = summary_json.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(
                f"Base summary JSON file does not exist: '{resolved}'. "
                "Verify --summary-json or omit it so other branches are not dropped."
            )
        return _read_json_dict(resolved)

    cached_path = cache_dir / "dist_size_summary.json"
    if from_gcs or not cached_path.is_file():
        return _download_summary_json(gcs_bucket, token)
    return _read_json_dict(cached_path, hint=_CACHE_RELOAD_HINT)


def _apply_nav_metadata(data: dict[str, Any]) -> dict[str, Any]:
    data["current_page"] = "distribution"
    data["nav_pages"] = list(SIDEBAR_NAV_PAGES)
    return data


def load_or_fetch_distribution_payload(
    summary_json: Path | None = None,
    from_gcs: bool = False,
    collect_live: bool = False,
    only_branches: Sequence[str] | None = None,
    history_limit: int = DEFAULT_HISTORY_LIMIT,
    token: str | None = None,
    cache_dir: Path = DEFAULT_DIST_CACHE_DIR,
    gcs_bucket: str = DEFAULT_DIST_GCS_BUCKET,
) -> tuple[dict[str, Any], str]:
    """Loads distribution summary JSON from file, cache, GCS, or live go/ab."""
    if summary_json is not None and not collect_live:
        resolved = summary_json.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(
                f"Summary JSON file does not exist: '{resolved}'. "
                "Verify --summary-json or omit it to fetch from cache or GCS."
            )
        return _apply_nav_metadata(_read_json_dict(resolved)), f"file:{resolved}"

    if collect_live:
        base_payload = (
            _load_base_payload(
                summary_json=summary_json,
                from_gcs=from_gcs,
                gcs_bucket=gcs_bucket,
                token=token,
                cache_dir=cache_dir,
            )
            if only_branches
            else None
        )
        payload = collect_distribution_payload(
            history_limit=history_limit,
            token=token,
            cache_dir=cache_dir,
            only_branches=only_branches,
            base_payload=base_payload,
        )
        return payload, "live:android-build"

    cached_path = cache_dir / "dist_size_summary.json"
    if not from_gcs and cached_path.is_file():
        data = _read_json_dict(cached_path, hint=_CACHE_RELOAD_HINT)
        return _apply_nav_metadata(data), f"cache:{cached_path}"

    data = _download_summary_json(gcs_bucket, token)
    _apply_nav_metadata(data)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_path.write_text(
        json.dumps(data, separators=(",", ":")), encoding="utf-8"
    )
    return data, f"gcs:gs://{gcs_bucket}/{DEFAULT_DIST_GCS_SUMMARY_OBJECT}"


def upload_distribution_to_gcs(
    html_text: str,
    payload: dict[str, Any],
    upload_summary_and_history: bool = False,
    bucket: str = DEFAULT_DIST_GCS_BUCKET,
    html_object: str = DEFAULT_DIST_GCS_HTML_OBJECT,
    summary_object: str = DEFAULT_DIST_GCS_SUMMARY_OBJECT,
    history_prefix: str = DEFAULT_DIST_GCS_HISTORY_PREFIX,
    token: str | None = None,
) -> list[str]:
    """Uploads distribution HTML (and optionally summary/history JSON) to GCS."""
    uploaded = [
        upload_gcs_object(
            data=html_text.encode("utf-8"),
            gcs_object_name=html_object,
            content_type="text/html; charset=utf-8",
            bucket=bucket,
            token=token,
        )
    ]
    if not upload_summary_and_history:
        return uploaded

    summary_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    uploaded.append(
        upload_gcs_object(
            data=summary_bytes,
            gcs_object_name=summary_object,
            content_type="application/json; charset=utf-8",
            bucket=bucket,
            token=token,
        )
    )
    generated_at = str(payload.get("generated_at") or "").strip()
    day_str = (generated_at or utc_now_z())[:10]
    hist_obj = f"{history_prefix}/{day_str}.json"
    uploaded.append(
        upload_gcs_object(
            data=summary_bytes,
            gcs_object_name=hist_obj,
            content_type="application/json; charset=utf-8",
            bucket=bucket,
            token=token,
        )
    )
    return uploaded
