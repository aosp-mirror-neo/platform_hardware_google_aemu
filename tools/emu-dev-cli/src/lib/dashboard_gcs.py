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

"""Google Cloud Storage upload/download helpers shared by dashboard publishers."""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request

from clients.artifact_service import AUTH_REMEDIATION
from clients.oauth import OAuthTokenManager
from clients.oauth_helpers import get_ssl_context

DEFAULT_DASHBOARD_BUCKET = "android-devtools-emulator-archive"


def _gcs_token_manager(scopes: list[str]) -> OAuthTokenManager:
    return OAuthTokenManager(
        scopes=scopes,
        env_vars=["GCS_OAUTH_TOKEN", "OAUTH2_TOKEN", "ANDROID_BUILD_TOKEN"],
    )


def _format_gcs_http_error(
    action: str, uri: str, exc: urllib.error.HTTPError
) -> RuntimeError:
    remediation = (
        AUTH_REMEDIATION
        if exc.code in (401, 403)
        else "Verify the GCS bucket/object name and network connectivity, then retry."
    )
    return RuntimeError(
        f"GCS {action} failed for {uri} (HTTP {exc.code}: {exc.reason}). "
        f"{remediation}"
    )


def _execute_gcs_http(
    url: str,
    *,
    token: str,
    method: str,
    data: bytes | None,
    content_type: str | None,
    action: str,
    uri: str,
) -> bytes:
    headers = {"Authorization": f"Bearer {token}"}
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(
            req, context=get_ssl_context(), timeout=60
        ) as resp:
            return resp.read()
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise RuntimeError(
            f"GCS {action} failed for {uri} (network error: {reason}). "
            "Check network or proxy access to storage.googleapis.com, then retry."
        ) from exc


def _gcs_request(
    *,
    action: str,
    method: str,
    url: str,
    uri: str,
    scopes: list[str],
    token: str | None,
    data: bytes | None = None,
    content_type: str | None = None,
) -> bytes:
    manager = _gcs_token_manager(scopes)
    resolved_token = (
        token or manager.get_token() or manager.fetch_oauth2l_token()
    )
    if not resolved_token:
        raise RuntimeError(
            f"Could not acquire OAuth2 token to {action} {uri}. "
            f"{AUTH_REMEDIATION}"
        )
    try:
        return _execute_gcs_http(
            url,
            token=resolved_token,
            method=method,
            data=data,
            content_type=content_type,
            action=action,
            uri=uri,
        )
    except urllib.error.HTTPError as first_exc:
        fallback = (
            manager.fetch_oauth2l_token()
            if first_exc.code in (401, 403)
            else None
        )
        if not fallback or fallback == resolved_token:
            raise _format_gcs_http_error(action, uri, first_exc) from first_exc
        try:
            return _execute_gcs_http(
                url,
                token=fallback,
                method=method,
                data=data,
                content_type=content_type,
                action=action,
                uri=uri,
            )
        except urllib.error.HTTPError as retry_exc:
            raise _format_gcs_http_error(action, uri, retry_exc) from retry_exc


def upload_gcs_object(
    data: bytes,
    gcs_object_name: str,
    content_type: str = "text/html; charset=utf-8",
    bucket: str = DEFAULT_DASHBOARD_BUCKET,
    token: str | None = None,
) -> str:
    """Uploads bytes to Google Cloud Storage and returns the gs:// URI."""
    encoded_bucket = urllib.parse.quote(bucket, safe="")
    encoded_name = urllib.parse.quote(gcs_object_name, safe="")
    url = (
        f"https://storage.googleapis.com/upload/storage/v1/b/{encoded_bucket}/o"
        f"?uploadType=media&name={encoded_name}"
    )
    uri = f"gs://{bucket}/{gcs_object_name}"
    _gcs_request(
        action="upload",
        method="POST",
        url=url,
        uri=uri,
        scopes=[
            "https://www.googleapis.com/auth/devstorage.read_write",
            "https://www.googleapis.com/auth/cloud-platform",
        ],
        token=token,
        data=data,
        content_type=content_type,
    )
    return uri


def download_gcs_object(
    gcs_object_name: str,
    bucket: str = DEFAULT_DASHBOARD_BUCKET,
    token: str | None = None,
) -> bytes:
    """Downloads an object from Google Cloud Storage and returns its raw bytes."""
    encoded_bucket = urllib.parse.quote(bucket, safe="")
    encoded_name = urllib.parse.quote(gcs_object_name, safe="")
    url = (
        f"https://storage.googleapis.com/storage/v1/b/{encoded_bucket}/o/"
        f"{encoded_name}?alt=media"
    )
    uri = f"gs://{bucket}/{gcs_object_name}"
    return _gcs_request(
        action="download",
        method="GET",
        url=url,
        uri=uri,
        scopes=[
            "https://www.googleapis.com/auth/devstorage.read_only",
            "https://www.googleapis.com/auth/devstorage.read_write",
            "https://www.googleapis.com/auth/cloud-platform",
        ],
        token=token,
    )
