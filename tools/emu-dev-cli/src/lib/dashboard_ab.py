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

"""Thread-safe Android Build v4 REST query client shared by dashboards."""

from __future__ import annotations

from datetime import datetime, timezone
import threading
from typing import Any
import urllib.parse

from clients.artifact_service import (
    ANDROID_BUILD_SCOPE,
    ANDROID_BUILD_TOKEN_ENV_VARS,
    AUTH_REMEDIATION,
    AUTH_RETRY_STATUS_CODES,
    BUILD_API_BASE_URL,
    HEADER_ACCEPT,
    HEADER_AUTHORIZATION,
    HEADER_QUOTA_PROJECT,
    HTTP_FORBIDDEN,
    HttpStatusError,
    HttpTransport,
    MIME_JSON,
    UrllibHttpTransport,
)
from clients.oauth import OAuthTokenManager
from clients.oauth_helpers import get_quota_project
from core.errors import AuthError, ExecutionError, UsageError


def normalize_ab_timestamp(raw_ts: Any) -> str:
    """Normalizes an Android Build epoch-ms or ISO timestamp to UTC Z format."""
    if not raw_ts:
        return ""
    s = str(raw_ts).strip()
    if s.isdigit():
        ts_ms = int(s)
        if ts_ms <= 0:
            return ""
        return datetime.fromtimestamp(
            ts_ms / 1000.0, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    if "T" in s and s.endswith("Z"):
        base = s[:-1].split(".", 1)[0]
        return f"{base}Z"
    return s


def _oldest_numeric_build_id(page: list[dict[str, Any]]) -> int | None:
    numeric = [
        int(b["buildId"])
        for b in page
        if isinstance(b, dict) and str(b.get("buildId", "")).isdigit()
    ]
    return min(numeric) if numeric else None


def _redact_url_for_log(url: str) -> str:
    """Strips query parameters, fragments, and userinfo from a URL before logging."""
    try:
        parsed = urllib.parse.urlsplit(url)
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:
        return "<unparseable URL>"
    if not parsed.scheme:
        return parsed.path
    host = parsed.hostname or ""
    return f"{parsed.scheme}://{host}{port}{parsed.path}"


class AbRestQueryClient:
    """Thread-safe Android Build v4 client built on clients.artifact_service."""

    def __init__(
        self,
        token: str | None = None,
        *,
        http_transport: HttpTransport | None = None,
        quota_project: str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._http: HttpTransport = http_transport or UrllibHttpTransport()
        self._token_mgr = OAuthTokenManager(
            scopes=[ANDROID_BUILD_SCOPE],
            env_vars=list(ANDROID_BUILD_TOKEN_ENV_VARS),
        )
        self.token: str | None = (
            token
            or self._token_mgr.get_token()
            or self._token_mgr.fetch_oauth2l_token()
        )
        self.quota_project: str | None = (
            quota_project if quota_project is not None else get_quota_project()
        )

    def _snapshot_auth(self) -> tuple[str | None, str | None]:
        with self._lock:
            return self.token, self.quota_project

    def _clear_quota_project(self, sent_quota: str) -> None:
        with self._lock:
            if self.quota_project == sent_quota:
                self.quota_project = None

    def _refresh_token_if_unchanged(self, sent_token: str | None) -> bool:
        with self._lock:
            if self.token and self.token != sent_token:
                return True
            fallback = self._token_mgr.fetch_oauth2l_token()
            if fallback and fallback != sent_token:
                self.token = fallback
                return True
            return False

    def get_json(
        self,
        url: str,
        _retried_quota: bool = False,
        _retried_tok: bool = False,
    ) -> dict[str, Any]:
        """Fetches JSON from Android Build v4 with synchronized 401/403 retries."""
        sent_token, sent_quota = self._snapshot_auth()
        headers = {HEADER_ACCEPT: MIME_JSON}
        if sent_token:
            headers[HEADER_AUTHORIZATION] = f"Bearer {sent_token}"
        if sent_quota:
            headers[HEADER_QUOTA_PROJECT] = sent_quota

        try:
            response = self._http.get(url, headers=headers, timeout_sec=45.0)
            return response.json()
        except HttpStatusError as exc:
            if (
                exc.status_code == HTTP_FORBIDDEN
                and sent_quota
                and not _retried_quota
            ):
                self._clear_quota_project(sent_quota)
                return self.get_json(
                    url, _retried_quota=True, _retried_tok=_retried_tok
                )
            if (
                exc.status_code in AUTH_RETRY_STATUS_CODES
                and not _retried_tok
                and self._refresh_token_if_unchanged(sent_token)
            ):
                return self.get_json(
                    url, _retried_quota=_retried_quota, _retried_tok=True
                )
            if exc.status_code in AUTH_RETRY_STATUS_CODES:
                raise AuthError(
                    f"Android Build API authentication failed for '{url}' "
                    f"(HTTP {exc.status_code}: {exc.reason}).",
                    remediation=AUTH_REMEDIATION,
                    details={"url": url, "http_status": exc.status_code},
                    cause=exc,
                ) from exc
            raise ExecutionError(
                f"Android Build API request to '{url}' failed "
                f"(HTTP {exc.status_code}: {exc.reason}).",
                remediation="Verify the build ID, branch, and target name in go/ab.",
                details={"url": url, "http_status": exc.status_code},
                cause=exc,
            ) from exc

    def get_bytes_range(
        self, url: str, byte_range: str, timeout_sec: float = 25.0
    ) -> bytes:
        """Fetches a byte range from a signed artifact URL with sanitized errors."""
        safe_url = _redact_url_for_log(url)
        try:
            response = self._http.get(
                url, headers={"Range": byte_range}, timeout_sec=timeout_sec
            )
            return response.body
        except HttpStatusError as exc:
            raise ExecutionError(
                f"Range request ({byte_range}) to '{safe_url}' failed "
                f"(HTTP {exc.status_code}: {exc.reason}).",
                remediation="Check artifact availability and network connectivity.",
                details={"url": safe_url, "http_status": exc.status_code},
            ) from None
        except (ExecutionError, OSError) as exc:
            cause = exc.__cause__ or exc
            detail = str(cause).replace(url, safe_url)
            raise ExecutionError(
                f"Range request ({byte_range}) to '{safe_url}' failed: {detail}.",
                remediation="Check network connectivity and corporate proxy / SSL settings.",
                details={"url": safe_url},
            ) from None

    def get_build_completion_time(self, build_id: str, target: str) -> str:
        """Returns the normalized UTC completion timestamp for a build."""
        enc_bid = urllib.parse.quote(str(build_id), safe="")
        enc_target = urllib.parse.quote(target, safe="")
        data = self.get_json(f"{BUILD_API_BASE_URL}/builds/{enc_bid}/{enc_target}")
        info = data.get("build", data) if isinstance(data, dict) else {}
        if not isinstance(info, dict):
            return ""
        return normalize_ab_timestamp(
            info.get("completionTimestamp") or info.get("creationTimestamp")
        )

    def _fetch_build_pages(
        self,
        params: str,
        *,
        max_pages: int,
        min_build_id: int | None,
    ) -> list[dict[str, Any]]:
        raw_builds: list[dict[str, Any]] = []
        page_url = f"{BUILD_API_BASE_URL}/builds?{params}"
        for _ in range(max(1, max_pages)):
            data = self.get_json(page_url)
            page = data.get("builds") or []
            if not isinstance(page, list) or not page:
                break
            raw_builds.extend(page)
            next_token = data.get("nextPageToken")
            oldest = _oldest_numeric_build_id(page)
            reached_min = (
                min_build_id is not None
                and oldest is not None
                and oldest < min_build_id
            )
            if not next_token or reached_min:
                break
            page_url = (
                f"{BUILD_API_BASE_URL}/builds?{params}&"
                + urllib.parse.urlencode({"pageToken": next_token})
            )
        return raw_builds

    def list_green_builds(
        self,
        ab_branch: str,
        target: str,
        limit: int | None = None,
        *,
        min_build_id: int | None = None,
        max_pages: int = 1,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]:
        """Lists successful submitted builds on `ab_branch`/`target` (newest first)."""
        if limit is not None and limit <= 0:
            raise UsageError(
                f"Build listing limit must be positive (got {limit}).",
                remediation="Pass a positive integer for --history-limit (e.g. 20).",
            )
        resolved_page_size = page_size or (
            max(limit * 2, 30) if limit is not None else 120
        )
        params = urllib.parse.urlencode(
            {
                "branches": ab_branch,
                "targets": target,
                "buildType": "SUBMITTED",
                "buildAttemptStatus": "COMPLETE",
                "pageSize": resolved_page_size,
            }
        )
        raw_builds = self._fetch_build_pages(
            params, max_pages=max_pages, min_build_id=min_build_id
        )
        green: list[dict[str, Any]] = []
        for b in raw_builds:
            if not isinstance(b, dict) or not b.get("successful"):
                continue
            bid_str = str(b.get("buildId", ""))
            if not bid_str:
                continue
            if min_build_id is not None and (
                not bid_str.isdigit() or int(bid_str) < min_build_id
            ):
                continue
            green.append(b)
            if limit is not None and len(green) >= limit:
                break
        return green

    def list_zip_artifacts(
        self, build_id: str, target: str
    ) -> list[dict[str, Any]]:
        """Lists `.zip` artifacts and their byte sizes for a build."""
        enc_bid = urllib.parse.quote(str(build_id), safe="")
        enc_target = urllib.parse.quote(target, safe="")
        params = urllib.parse.urlencode(
            {"nameRegexp": r".*\.zip$", "pageSize": 1000}
        )
        url = (
            f"{BUILD_API_BASE_URL}/builds/{enc_bid}/{enc_target}"
            f"/attempts/latest/artifacts?{params}"
        )
        data = self.get_json(url)
        raw_artifacts = data.get("artifacts") or []
        zips = [
            {"name": art.get("name", ""), "size": int(art.get("size", 0))}
            for art in raw_artifacts
            if isinstance(art, dict) and str(art.get("name", "")).endswith(".zip")
        ]
        zips.sort(key=lambda item: item["name"])
        return zips
