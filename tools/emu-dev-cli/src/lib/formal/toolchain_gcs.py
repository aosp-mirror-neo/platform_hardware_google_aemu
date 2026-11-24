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
"""Two-step authenticated GCS HTTPS fetcher with scoped OAuth eviction."""

from __future__ import annotations

from collections.abc import Callable, MutableMapping
import http.client
from pathlib import Path
import ssl
import threading
from typing import Any, Final
import urllib.error
import urllib.request

from clients.oauth import OAuthTokenManager, get_quota_project, get_ssl_context
from core.actor_policy import CredentialProbeRoots
from core.errors import redact_sensitive_text
from core.process import ProcessRunner
from lib.formal.toolchain_gcs_http import (
    AllowlistedRedirectHandler as _AllowlistedRedirectHandler,
    close_quietly as _close_quietly,
    decode_utf8 as _decode_utf8,
    default_ssl_opener as _default_ssl_opener,
    format_auth_header as _format_auth_header,
    non_auth_http_remediation as _non_auth_http_remediation,
    read_http_error_body as _read_http_error_body,
    stream_to_staging_with_sha256 as _stream_to_staging_with_sha256,
    summarize_error as _summarize_error,
)
from lib.formal.toolchain_lock import make_staging_path
from lib.formal.toolchain_models import (
    ArtifactSpec,
    GcsAttemptRecord,
    GcsDownloadPolicy,
    require_pinned_sha256,
)
from lib.formal.toolchain_parsing import (
    build_gcs_media_url,
    is_user_project_missing_error,
    sanitize_url_for_log,
    validate_https_host_url,
)
from lib.formal.toolchain_types import (
    DEFAULT_GCS_HOST,
    GCS_OAUTH_ENV_VAR,
    GCS_READONLY_SCOPE,
    HEADER_AUTHORIZATION,
    HEADER_QUOTA_PROJECT,
    ToolchainAuthError,
    ToolchainError,
    ToolchainIntegrityError,
    validate_header_value,
    validate_host_name,
)

_HTTP_OK: Final[int] = 200
_AUTH_CODES: Final[frozenset[int]] = frozenset({401, 403})
_REMEDIATION_AUTH: Final[str] = (
    "Run 'gcert' on gLinux, run 'gcloud auth application-default login', or "
    f"export {GCS_OAUTH_ENV_VAR} with '{GCS_READONLY_SCOPE}' scope.")


def create_gcs_token_manager(
    *,
    runner: ProcessRunner | None = None,
    probe_roots: CredentialProbeRoots | None = None,
    env: MutableMapping[str, str] | None = None,
) -> OAuthTokenManager:
    """Builds an `OAuthTokenManager` scoped to `AEMU_GCS_OAUTH_TOKEN`."""
    return OAuthTokenManager(scopes=[GCS_READONLY_SCOPE],
                             env_vars=[GCS_OAUTH_ENV_VAR],
                             runner=runner,
                             probe_roots=probe_roots,
                             env=env)


def _format_exhausted_auth_error(
    spec: ArtifactSpec,
    tried: int,
    attempts: list[GcsAttemptRecord],
) -> tuple[str, dict[str, Any]]:
    details: dict[str, Any] = {
        "gcs_uri": spec.gcs_uri,
        "attempted_count": tried,
    }
    if not tried:
        return f"No OAuth2 token found for '{spec.gcs_uri}'.", details
    last = attempts[-1]
    details["last_status_code"] = last.status_code
    details["last_used_quota_project"] = last.used_quota_project
    details["last_quota_project"] = last.quota_project
    details["last_outcome"] = last.outcome
    details["last_error_summary"] = last.error_summary
    qp_note = (f" with {HEADER_QUOTA_PROJECT}={last.quota_project!r}" if
               last.used_quota_project else f" without {HEADER_QUOTA_PROJECT}")
    tail = f": {last.error_summary}" if last.error_summary else ""
    msg = (f"No valid OAuth2 token available for '{spec.gcs_uri}' "
           f"(tried {tried} rejected candidate(s); last HTTP "
           f"{last.status_code}{qp_note}{tail}).")
    return msg, details


class GcsFetcher:
    """Downloads SHA-256-pinned objects from GCS using two-step quota fallback.

    Fetches WITHOUT `X-Goog-User-Project` first. Retries the SAME token WITH
    `X-Goog-User-Project` only if GCS returns HTTP 400/403 `UserProjectMissing`,
    before calling `evict_rejected_token(token)`. Saves a token via
    `save_cached_token(token)` only after HTTP 200 and verified SHA-256 match.
    """

    def __init__(
        self,
        *,
        token_manager: OAuthTokenManager | None = None,
        runner: ProcessRunner | None = None,
        probe_roots: CredentialProbeRoots | None = None,
        env: MutableMapping[str, str] | None = None,
        quota_project: str | None = None,
        urlopen: Callable[..., Any] | None = None,
        ssl_context_factory: Callable[[], ssl.SSLContext] | None = None,
        policy: GcsDownloadPolicy | None = None,
        gcs_host: str = DEFAULT_GCS_HOST,
    ) -> None:
        self._policy = GcsDownloadPolicy() if policy is None else policy
        clean_host = validate_host_name(gcs_host)
        if clean_host not in self._policy.allowed_hosts:
            raise ToolchainIntegrityError(
                f"Refusing GCS host {clean_host!r} outside allowlist "
                f"{sorted(self._policy.allowed_hosts)}.",
                remediation="Use an allowlisted GCS endpoint host.")
        self._gcs_host = clean_host
        self._env = env
        self._probe_roots = probe_roots
        self._token_manager = (token_manager if token_manager is not None else
                               create_gcs_token_manager(runner=runner,
                                                        probe_roots=probe_roots,
                                                        env=env))
        self._quota_project = quota_project
        self._urlopen = urlopen
        self._ssl_factory = (get_ssl_context if ssl_context_factory is None else
                             ssl_context_factory)
        self._attempts_lock = threading.Lock()
        self._last_attempts: tuple[GcsAttemptRecord, ...] = ()

    @property
    def token_manager(self) -> OAuthTokenManager:
        """Returns the scoped `OAuthTokenManager` instance."""
        return self._token_manager

    @property
    def last_attempts(self) -> tuple[GcsAttemptRecord, ...]:
        """Returns token-free audit records from the last download call."""
        with self._attempts_lock:
            return self._last_attempts

    def _set_last_attempts(self, attempts: list[GcsAttemptRecord]) -> None:
        with self._attempts_lock:
            self._last_attempts = tuple(attempts)

    def _resolve_quota_project(self) -> str | None:
        if self._quota_project is not None:
            stripped = self._quota_project.strip()
            return (validate_header_value(stripped, HEADER_QUOTA_PROJECT)
                    if stripped else None)
        resolved = str(
            get_quota_project(self._probe_roots, env=self._env) or "").strip()
        return (validate_header_value(resolved, HEADER_QUOTA_PROJECT)
                if resolved else None)

    def _open_request(self, req: urllib.request.Request) -> Any:
        timeout = self._policy.timeout_sec
        if self._urlopen is not None:
            resp = self._urlopen(req, timeout=timeout)
        else:
            resp = _default_ssl_opener(req,
                                       timeout=timeout,
                                       ssl_context=self._ssl_factory(),
                                       allowed_hosts=self._policy.allowed_hosts)
        geturl = getattr(resp, "geturl", None)
        final_url = geturl() if callable(geturl) else None
        if isinstance(final_url, str) and final_url:
            try:
                validate_https_host_url(
                    final_url, allowed_hosts=self._policy.allowed_hosts)
            except BaseException:
                _close_quietly(resp)
                raise
        return resp

    def _execute_get(
        self,
        url: str,
        token: str,
        dest_dir: Path,
        expected_sha: str,
        max_bytes: int,
        label: str,
        quota_project: str | None,
    ) -> tuple[Path | None, int, str]:
        headers = {HEADER_AUTHORIZATION: _format_auth_header(token)}
        if quota_project is not None:
            headers[HEADER_QUOTA_PROJECT] = validate_header_value(
                quota_project, HEADER_QUOTA_PROJECT)
        req = urllib.request.Request(url, headers=headers, method="GET")
        staging = make_staging_path(dest_dir, "dl")
        try:
            with self._open_request(req) as resp:
                status = getattr(resp, "status", _HTTP_OK)
                if not isinstance(status, int) or isinstance(status, bool):
                    status = _HTTP_OK
                if status != _HTTP_OK:
                    raw = resp.read(self._policy.max_error_body_bytes)
                    return None, status, _decode_utf8(raw)
                _stream_to_staging_with_sha256(
                    resp,
                    staging,
                    expected_sha256=expected_sha,
                    chunk_bytes=self._policy.chunk_bytes,
                    max_bytes=max_bytes,
                    label=label)
                return staging, _HTTP_OK, ""
        except urllib.error.HTTPError as exc:
            try:
                body = _read_http_error_body(exc,
                                             self._policy.max_error_body_bytes)
            finally:
                _close_quietly(exc)
            return None, int(exc.code), body
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError,
                OSError) as exc:
            safe_url = sanitize_url_for_log(url)
            raise ToolchainError(
                f"Network error downloading {label} from '{safe_url}': "
                f"{redact_sensitive_text(str(exc))}",
                error_code="TOOLCHAIN_NETWORK_ERROR",
                remediation="Verify HTTPS connectivity to GCS and retry.",
                cause=exc) from exc

    def _record_outcome_or_raise(
        self,
        attempts: list[GcsAttemptRecord],
        url: str,
        spec: ArtifactSpec,
        token: str,
        status: int,
        body: str,
        rejected: set[str],
        quota_proj: str | None,
    ) -> None:
        summary = _summarize_error(body)
        used_qp = quota_proj is not None
        if status in _AUTH_CODES:
            attempts.append(
                GcsAttemptRecord(url, used_qp, quota_proj, status,
                                 "auth_rejected", summary))
            rejected.add(token)
            self._token_manager.evict_rejected_token(token)
            return
        attempts.append(
            GcsAttemptRecord(url, used_qp, quota_proj, status, "http_error",
                             summary))
        hdr_note = (f" with {HEADER_QUOTA_PROJECT}={quota_proj!r}"
                    if used_qp else "")
        raise ToolchainError(
            f"GCS download failed for '{spec.gcs_uri}'{hdr_note} "
            f"(HTTP {status}): {summary}",
            remediation=_non_auth_http_remediation(status),
            details={
                "gcs_uri": spec.gcs_uri,
                "status_code": status
            })

    def download_pinned(
        self,
        spec: ArtifactSpec,
        dest_dir: Path,
        *,
        user_token: str | None = None,
    ) -> Path:
        """Downloads `spec` into a verified staging file inside `dest_dir`."""
        expected_sha = require_pinned_sha256(spec)
        max_bytes = min(spec.max_bytes, self._policy.max_download_bytes)
        url = build_gcs_media_url(spec.bucket,
                                  spec.object_path,
                                  host=self._gcs_host,
                                  allowed_hosts=self._policy.allowed_hosts)
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ToolchainError(
                f"Failed to create staging directory '{dest_dir}' while "
                f"downloading {spec.name}: {exc}",
                error_code="TOOLCHAIN_STORAGE_ERROR",
                remediation=("Check cache directory permissions and free disk "
                             "space."),
                cause=exc) from exc
        attempts: list[GcsAttemptRecord] = []
        rejected: set[str] = set()
        attempted: set[str] = set()
        try:
            for token in self._token_manager.iter_candidate_tokens(
                    rejected, user_token=user_token):
                if token in attempted:
                    continue
                attempted.add(token)
                staged, status, body = self._execute_get(
                    url, token, dest_dir, expected_sha, max_bytes, spec.name,
                    None)
                if staged is not None:
                    attempts.append(
                        GcsAttemptRecord(url, False, None, _HTTP_OK, "ok"))
                    self._token_manager.save_cached_token(token)
                    return staged
                if is_user_project_missing_error(status, body):
                    attempts.append(
                        GcsAttemptRecord(url, False, None, status,
                                         "user_project_missing",
                                         _summarize_error(body)))
                    qp = self._resolve_quota_project()
                    if not qp:
                        raise ToolchainAuthError(
                            f"GCS bucket '{spec.bucket}' requires Requester "
                            f"Pays '{HEADER_QUOTA_PROJECT}', but no quota "
                            "project is set.",
                            remediation=("Set GOOGLE_CLOUD_QUOTA_PROJECT or "
                                         "pass quota_project."),
                            details={"gcs_uri": spec.gcs_uri})
                    staged2, status2, body2 = self._execute_get(
                        url, token, dest_dir, expected_sha, max_bytes,
                        spec.name, qp)
                    if staged2 is not None:
                        attempts.append(
                            GcsAttemptRecord(url, True, qp, _HTTP_OK, "ok"))
                        self._token_manager.save_cached_token(token)
                        return staged2
                    self._record_outcome_or_raise(attempts, url, spec, token,
                                                  status2, body2, rejected, qp)
                else:
                    self._record_outcome_or_raise(attempts, url, spec, token,
                                                  status, body, rejected, None)
                if len(attempted) >= self._policy.max_token_attempts:
                    break
        finally:
            self._set_last_attempts(attempts)

        msg, details = _format_exhausted_auth_error(spec, len(attempted),
                                                    attempts)
        raise ToolchainAuthError(msg,
                                 remediation=_REMEDIATION_AUTH,
                                 details=details)
