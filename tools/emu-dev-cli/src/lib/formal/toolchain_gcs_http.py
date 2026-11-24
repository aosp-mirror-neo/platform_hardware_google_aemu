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
"""Low-level HTTPS redirect, streaming, and redaction helpers for GCS."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import hashlib
import os
from pathlib import Path
import ssl
from typing import Any, Final
import urllib.error
import urllib.request

from core.errors import redact_sensitive_text
from lib.formal.toolchain_parsing import validate_https_host_url
from lib.formal.toolchain_types import (
    HEADER_AUTHORIZATION,
    HEADER_QUOTA_PROJECT,
    ToolchainError,
    ToolchainIntegrityError,
    validate_header_value,
)

ERROR_PREVIEW_CHARS: Final[int] = 240
SENSITIVE_REDIRECT_HEADERS: Final[frozenset[str]] = frozenset({
    HEADER_AUTHORIZATION.lower(),
    HEADER_QUOTA_PROJECT.lower(),
})
_STORAGE_REMEDIATION: Final[str] = (
    "Check cache directory permissions and free disk space.")


def close_quietly(stream: Any) -> None:
    """Closes an HTTP response / `HTTPError` stream without raising."""
    close_fn = getattr(stream, "close", None)
    if callable(close_fn):
        with contextlib.suppress(OSError, ValueError):
            close_fn()


def strip_headers_case_insensitive(
    req: urllib.request.Request,
    names_lower: frozenset[str],
) -> None:
    """Removes matching headers case-insensitively from a `Request`."""
    for bucket in (req.headers, req.unredirected_hdrs):
        for key in list(bucket):
            if key.lower() in names_lower:
                bucket.pop(key, None)


class AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforces HTTPS allowlist and strips credentials on host changes."""

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        self._allowed_hosts = allowed_hosts

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Mapping[str, str],
        newurl: str,
    ) -> urllib.request.Request | None:
        try:
            new_host, _ = validate_https_host_url(
                newurl, allowed_hosts=self._allowed_hosts)
            old_host, _ = validate_https_host_url(
                req.full_url, allowed_hosts=self._allowed_hosts)
            redirected = super().redirect_request(req, fp, code, msg, headers,
                                                  newurl)
        except BaseException:
            close_quietly(fp)
            raise
        if redirected is not None and new_host != old_host:
            strip_headers_case_insensitive(redirected,
                                           SENSITIVE_REDIRECT_HEADERS)
        return redirected


def format_auth_header(token: str) -> str:
    """Formats a single-line ASCII `Authorization` header value."""
    cleaned = validate_header_value(token, HEADER_AUTHORIZATION)
    return cleaned if cleaned.startswith("Basic ") else f"Bearer {cleaned}"


def decode_utf8(raw: Any) -> str:
    """Decodes response bytes using UTF-8 replacement fallback."""
    return raw.decode("utf-8", errors="replace") if isinstance(
        raw, (bytes, bytearray)) else str(raw)


def read_http_error_body(exc: urllib.error.HTTPError, max_bytes: int) -> str:
    """Reads up to `max_bytes` from an `HTTPError` payload stream."""
    try:
        return decode_utf8(exc.read(max_bytes))
    except (OSError, ValueError):
        return ""


def summarize_error(text: str) -> str:
    """Collapses, redacts, and truncates an HTTP error payload summary."""
    single = " ".join(redact_sensitive_text(text).split())
    if len(single) <= ERROR_PREVIEW_CHARS:
        return single
    return single[:ERROR_PREVIEW_CHARS] + "..."


def non_auth_http_remediation(status: int) -> str:
    """Returns actionable remediation copy for non-auth GCS HTTP statuses."""
    if status == 404:
        return ("Verify the mirrored object exists in GCS and the toolchain "
                "manifest pin is current.")
    if status == 429 or status >= 500:
        return "Transient GCS error; retry the download later."
    return ("Verify the GCS bucket/object path, quota project setting, and "
            "request parameters.")


def default_ssl_opener(
    req: urllib.request.Request,
    *,
    timeout: float,
    ssl_context: ssl.SSLContext,
    allowed_hosts: frozenset[str],
) -> Any:
    """Opens `req` using an HTTPS opener enforcing `allowed_hosts`."""
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl_context),
        AllowlistedRedirectHandler(allowed_hosts))
    return opener.open(req, timeout=timeout)


def _storage_error(action: str, staging_path: Path, label: str,
                   exc: OSError) -> ToolchainError:
    return ToolchainError(
        f"Cache storage error {action} '{staging_path}' while downloading "
        f"{label}: {exc}",
        error_code="TOOLCHAIN_STORAGE_ERROR",
        remediation=_STORAGE_REMEDIATION,
        cause=exc)


def stream_to_staging_with_sha256(
    response: Any,
    staging_path: Path,
    *,
    expected_sha256: str,
    chunk_bytes: int,
    max_bytes: int,
    label: str,
) -> tuple[str, int]:
    """Streams `response` into `staging_path`, separating storage vs net IO."""
    digest = hashlib.sha256()
    total = 0
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(os.fspath(staging_path), flags, 0o600)
    except OSError as exc:
        raise _storage_error("creating staging file", staging_path, label,
                             exc) from exc
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except BaseException as exc:
            with contextlib.suppress(OSError):
                os.close(fd)
            if isinstance(exc, OSError):
                raise _storage_error("opening staging file", staging_path,
                                     label, exc) from exc
            raise
        with fh:
            while True:
                # Let network read OSError/HTTPException bubble unwrapped.
                chunk = response.read(chunk_bytes)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray)):
                    raise ToolchainIntegrityError(
                        f"Non-bytes chunk returned while downloading {label}.")
                total += len(chunk)
                if total > max_bytes:
                    raise ToolchainIntegrityError(
                        f"Downloaded {label} exceeds max size limit "
                        f"({max_bytes} bytes).",
                        remediation="Verify archive pin and max_bytes policy.")
                digest.update(chunk)
                try:
                    fh.write(chunk)
                except OSError as exc:
                    raise _storage_error("writing staging file", staging_path,
                                         label, exc) from exc
            try:
                fh.flush()
                os.fsync(fh.fileno())
            except OSError as exc:
                raise _storage_error("flushing staging file", staging_path,
                                     label, exc) from exc
    except BaseException:
        with contextlib.suppress(OSError):
            staging_path.unlink()
        raise
    actual = digest.hexdigest()
    if actual != expected_sha256:
        with contextlib.suppress(OSError):
            staging_path.unlink()
        raise ToolchainIntegrityError(
            f"SHA-256 mismatch downloading {label}: expected "
            f"{expected_sha256}, got {actual}.",
            remediation="Verify mirrored GCS object matches pinned SHA-256.",
            details={
                "artifact": label,
                "expected_sha256": expected_sha256,
                "actual_sha256": actual,
                "bytes_downloaded": total
            })
    return actual, total
