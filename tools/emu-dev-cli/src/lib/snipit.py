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

"""Cross-platform client for uploading static images to screenshot.googleplex.com (SnipIt).

Supports gLinux, gMac, and gWindows by priming App Engine (`SACSID`) and
BeyondCorp (`__Secure-GSSO_UberProxy`) cookies via `gosso` (go/gosso-tool) and
uploading multipart payloads over the best available host transport
(`uplink-soecks`, `sso_client`, `gosso`, or Python `urllib`).
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import platform
import shutil
import subprocess
import tempfile
from typing import Any
import urllib.parse

from lib.corp_sso import (
    apply_xsrf_headers,
    build_corp_env,
    fetch_via_urllib,
    find_gosso_binary,
    find_sso_client_binary,
    find_uplink_soecks_binary,
    get_platform_auth_hint,
    inspect_transports,
    is_sso_intercept,
    load_gosso_cookie_map,
    parse_corp_json_object,
    redact_sensitive_text,
    run_gosso,
    set_private_file_mode,
    summarize_gosso_failures as _summarize_gosso_failures,
    upload_via_gosso as _upload_via_gosso,
    upload_via_sso_client as _upload_via_sso_client,
    upload_via_uplink_soecks as _upload_via_uplink_soecks,
    upload_via_urllib as _upload_via_urllib,
)

SNIPIT_WEB_BASE_URL = "https://screenshot.googleplex.com"
SNIPIT_API_BASE_URL = "https://api-dot-screenshot.googleplex.com"
RESERVE_IMAGE_URL = f"{SNIPIT_API_BASE_URL}/api/image"
PRIME_API_URL = f"{RESERVE_IMAGE_URL}?page_size=1"
CONFLOGIN_API_URL = (
    f"{SNIPIT_API_BASE_URL}/_ah/conflogin?continue={RESERVE_IMAGE_URL}"
)

MULTIPART_BOUNDARY = "SnipItUploadBoundary987654321"
COPY_CHUNK_BYTES = 1024 * 1024
CONFLOGIN_TIMEOUT_SEC = 15
LOAS_PRIME_TIMEOUT_SEC = 20
PRIVATE_DIR_MODE = 0o700
MAX_ERROR_SNIPPET_CHARS = 200
MAX_OUT_SNIPPET_CHARS = 120
from lib.snipit_image import (  # noqa: F401
    GIF87A_SIGNATURE,
    GIF89A_SIGNATURE,
    GIF_MIN_HEADER_LEN,
    JPEG_EOI_MARKER,
    JPEG_MARKER_PREFIX,
    JPEG_SOF_MARKERS,
    JPEG_SOI_MARKER,
    JPEG_SOS_MARKER,
    MAX_HEADER_READ_BYTES,
    MIN_SCALE_FACTOR,
    PNG_MIN_HEADER_LEN,
    PNG_SIGNATURE,
    RIFF_SIGNATURE,
    SUPPORTED_IMAGE_MIMES,
    VIDEO_EXTENSIONS,
    WEBP_DIM_MASK_14BIT,
    WEBP_DIM_MASK_16BIT,
    WEBP_MIN_HEADER_LEN,
    WEBP_SIGNATURE,
    WEBP_VP8L_CHUNK,
    WEBP_VP8L_SIGNATURE_BYTE,
    WEBP_VP8X_CHUNK,
    WEBP_VP8_CHUNK,
    WEBP_VP8_START_CODE,
    _parse_gif_dimensions,
    _parse_jpeg_dimensions,
    _parse_png_dimensions,
    _parse_webp_dimensions,
    detect_image_dimensions,
    detect_image_mime,
    display_px,
    validate_image_file,
    validate_scale_factor,
)


@dataclass(frozen=True)
class SnipitUploadResult:
    """Metadata returned after uploading a static screenshot to SnipIt."""

    url: str
    shortlink: str
    image_id: str
    title: str
    source_file: str
    mime_type: str
    size_bytes: int
    transport: str


def parse_reservation_response(raw_text: str) -> tuple[str, str] | None:
    """Extracts `(image_id, upload_url)` from SnipIt's `POST /api/image` JSON response."""
    parsed = parse_corp_json_object(raw_text)
    if not parsed:
        return None
    upload_url = parsed.get("upload_url")
    image_meta = parsed.get("image")
    if not isinstance(upload_url, str) or not upload_url.strip():
        return None
    if not isinstance(image_meta, dict):
        return None
    image_id = image_meta.get("imageid")
    if not isinstance(image_id, str) or not image_id.strip():
        return None
    return image_id.strip(), upload_url.strip()


def _refresh_linux_loas_cookies(
    gosso_bin: str,
    cookie_jar_path: str,
    env: dict[str, str],
    cookies: dict[str, str],
) -> None:
    """Refreshes SnipIt BeyondCorp/LOAS cookies on gLinux when available."""
    if platform.system().lower() != "linux":
        return
    loas_jar = f"{cookie_jar_path}.loas"
    try:
        for url in (f"{SNIPIT_WEB_BASE_URL}/", PRIME_API_URL):
            run_gosso(
                gosso_bin,
                url,
                env,
                loas_jar,
                timeout_sec=LOAS_PRIME_TIMEOUT_SEC,
                use_loas=True,
            )
        loas_cookies = load_gosso_cookie_map([loas_jar])
        for key, val in loas_cookies.items():
            if key == "__Secure-GSSO_UberProxy" or key not in cookies:
                cookies[key] = val
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        try:
            if os.path.exists(loas_jar):
                os.remove(loas_jar)
        except OSError:
            pass


def prime_snipit_cookies(
    gosso_bin: str, cookie_jar_path: str, env: dict[str, str]
) -> dict[str, str]:
    """Primes SnipIt BeyondCorp and App Engine cookies into `cookie_jar_path`."""
    try:
        gosso_runs = [
            run_gosso(gosso_bin, f"{SNIPIT_WEB_BASE_URL}/", env, cookie_jar_path),
            run_gosso(gosso_bin, PRIME_API_URL, env, cookie_jar_path),
        ]
        cookies = load_gosso_cookie_map([cookie_jar_path])
        if cookies and "SACSID" not in cookies:
            fetch_via_urllib(
                CONFLOGIN_API_URL, cookie_jar_path, CONFLOGIN_TIMEOUT_SEC
            )
            cookies = load_gosso_cookie_map([cookie_jar_path])
        if "SACSID" not in cookies:
            gosso_runs.append(
                run_gosso(gosso_bin, CONFLOGIN_API_URL, env, cookie_jar_path)
            )
            cookies = load_gosso_cookie_map([cookie_jar_path])
    except (OSError, subprocess.SubprocessError) as exc:
        reason = redact_sensitive_text(str(exc))
        raise RuntimeError(
            f"Unable to prime SnipIt corporate SSO cookies via `gosso` ({reason}). "
            f"{get_platform_auth_hint()}"
        ) from exc

    _refresh_linux_loas_cookies(gosso_bin, cookie_jar_path, env, cookies)
    if not cookies:
        failure_reason = _summarize_gosso_failures(gosso_runs)
        raise RuntimeError(
            f"Unable to prime SnipIt corporate SSO cookies via `gosso` ({failure_reason}). "
            f"{get_platform_auth_hint()}"
        )
    return cookies


def write_reserve_body(reserve_file: str, title: str) -> int:
    """Writes `application/x-www-form-urlencoded` reservation payload to `reserve_file`."""
    encoded = urllib.parse.urlencode({"title": title}).encode("utf-8")
    with open(reserve_file, "wb") as out:
        out.write(encoded)
    set_private_file_mode(reserve_file)
    return len(encoded)


def write_multipart_body(
    body_file: str,
    image_id: str,
    image_path: str,
    mime_type: str,
    dimensions: tuple[int, int] | None = None,
    device_scale_factor: float = 1.0,
    boundary: str = MULTIPART_BOUNDARY,
) -> int:
    """Streams a SnipIt `multipart/form-data` payload to `body_file` and returns byte size."""
    fields: list[tuple[str, str]] = [("imageid", image_id)]
    if dimensions is not None:
        raw_w, raw_h = dimensions
        if raw_w > 0 and raw_h > 0:
            fields.append(("width", str(display_px(raw_w, device_scale_factor))))
            fields.append(("height", str(display_px(raw_h, device_scale_factor))))

    filename = (
        os.path.basename(image_path)
        .replace('"', "%22")
        .replace("\r", "")
        .replace("\n", "")
    )
    with open(body_file, "wb") as out:
        for field_name, field_value in fields:
            out.write(f"--{boundary}\r\n".encode("utf-8"))
            out.write(
                f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'.encode(
                    "utf-8"
                )
            )
            out.write(f"{field_value}\r\n".encode("utf-8"))

        out.write(f"--{boundary}\r\n".encode("utf-8"))
        out.write(
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(
                "utf-8"
            )
        )
        out.write(f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"))
        with open(image_path, "rb") as img_fh:
            shutil.copyfileobj(img_fh, out, COPY_CHUNK_BYTES)
        out.write(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    set_private_file_mode(body_file)
    return os.path.getsize(body_file)


def build_snipit_headers(
    content_type: str, cookies: dict[str, str], content_length: int | None = None
) -> dict[str, str]:
    """Constructs SnipIt request headers with XSRF cookies when present."""
    headers: dict[str, str] = {
        "Origin": SNIPIT_WEB_BASE_URL,
        "Referer": f"{SNIPIT_WEB_BASE_URL}/",
        "X-Goog-AuthUser": "0",
        "Content-Type": content_type,
    }
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    apply_xsrf_headers(headers, cookies)
    return headers


def _build_post_transports(
    *,
    soecks_bin: str | None,
    sso_client_bin: str | None,
    gosso_bin: str,
    cookie_header: str,
    cookie_jar_path: str,
    tmpdir: str,
    env: dict[str, str],
) -> list[tuple[str, Any]]:
    """Returns ordered `(transport_name, post_fn(url, body_file, headers))` fallbacks."""
    attempts: list[tuple[str, Any]] = []
    if soecks_bin:
        attempts.append(
            (
                "uplink-soecks",
                lambda url, body, hdrs: _upload_via_uplink_soecks(
                    soecks_bin, url, body, hdrs, cookie_header
                ),
            )
        )
    if sso_client_bin:
        attempts.append(
            (
                "sso_client",
                lambda url, body, hdrs: _upload_via_sso_client(
                    sso_client_bin, url, body, hdrs, cookie_header, tmpdir, env
                ),
            )
        )
    attempts.append(
        (
            "gosso",
            lambda url, body, hdrs: _upload_via_gosso(
                gosso_bin, url, body, hdrs, cookie_jar_path, env
            ),
        )
    )
    attempts.append(
        (
            "urllib",
            lambda url, body, hdrs: _upload_via_urllib(
                url, body, hdrs, cookie_jar_path
            ),
        )
    )
    return attempts


def _format_attempt_failure(diag: str, out_text: str, fallback_msg: str) -> str:
    snippet = " ".join(out_text.split())[:MAX_OUT_SNIPPET_CHARS]
    raw_diag = f"{diag}: {snippet}" if diag and snippet else (diag or snippet)
    return redact_sensitive_text(raw_diag) or fallback_msg


def _execute_snipit_upload_attempts(
    *,
    attempts: list[tuple[str, Any]],
    reserve_file: str,
    reserve_headers: dict[str, str],
    body_file: str,
    cookies: dict[str, str],
    image_path: str,
    mime_type: str,
    dimensions: tuple[int, int] | None,
    device_scale_factor: float,
) -> tuple[str, str]:
    """Reserves a fresh SnipIt ID and uploads bytes across host transports."""
    errors: list[str] = []
    for transport_name, post_fn in attempts:
        res_ok, res_out, res_diag = post_fn(
            RESERVE_IMAGE_URL, reserve_file, reserve_headers
        )
        reserved = parse_reservation_response(res_out) if res_ok or res_out else None
        if not reserved:
            reason = _format_attempt_failure(
                res_diag, res_out, "reservation returned no image ID"
            )
            errors.append(f"{transport_name} (reserve): {reason}")
            continue

        image_id, upload_url = reserved
        body_len = write_multipart_body(
            body_file=body_file,
            image_id=image_id,
            image_path=image_path,
            mime_type=mime_type,
            dimensions=dimensions,
            device_scale_factor=device_scale_factor,
        )
        upload_headers = build_snipit_headers(
            f"multipart/form-data; boundary={MULTIPART_BOUNDARY}",
            cookies,
            content_length=body_len,
        )
        up_ok, up_out, up_diag = post_fn(upload_url, body_file, upload_headers)
        if up_ok and not is_sso_intercept(up_out):
            return image_id, transport_name

        reason = _format_attempt_failure(
            up_diag, up_out, "multipart image upload failed"
        )
        errors.append(f"{transport_name} (upload): {reason}")

    joined_errors = "; ".join(errors)
    raise RuntimeError(
        f"SnipIt screenshot upload failed across all transports ({joined_errors}). "
        f"{get_platform_auth_hint()}"
    )


def upload_snipit(
    image_path: str,
    title: str | None = None,
    device_scale_factor: float = 1.0,
) -> SnipitUploadResult:
    """Validates and uploads a local static image to `screenshot.googleplex.com`."""
    scale = validate_scale_factor(device_scale_factor)
    abs_path, mime_type, size_bytes = validate_image_file(image_path)
    resolved_title = (title or "").strip() or os.path.basename(abs_path)
    dimensions = detect_image_dimensions(abs_path)

    gosso_bin = find_gosso_binary()
    if not gosso_bin:
        raise RuntimeError(
            "Required corporate authentication tool `gosso` was not found. "
            f"{get_platform_auth_hint()}"
        )

    env = build_corp_env()
    soecks_bin = find_uplink_soecks_binary()
    sso_client_bin = find_sso_client_binary()

    with tempfile.TemporaryDirectory(prefix="emu_snipit_") as tmpdir:
        if platform.system().lower() != "windows":
            os.chmod(tmpdir, PRIVATE_DIR_MODE)
        cookie_jar_path = os.path.join(tmpdir, "cookies.json")
        reserve_file = os.path.join(tmpdir, "reserve.txt")
        body_file = os.path.join(tmpdir, "body.bin")

        cookies = prime_snipit_cookies(gosso_bin, cookie_jar_path, env)
        reserve_len = write_reserve_body(reserve_file, resolved_title)
        reserve_headers = build_snipit_headers(
            "application/x-www-form-urlencoded",
            cookies,
            content_length=reserve_len,
        )
        attempts = _build_post_transports(
            soecks_bin=soecks_bin,
            sso_client_bin=sso_client_bin,
            gosso_bin=gosso_bin,
            cookie_header="; ".join(f"{k}={v}" for k, v in cookies.items()),
            cookie_jar_path=cookie_jar_path,
            tmpdir=tmpdir,
            env=env,
        )
        image_id, transport_name = _execute_snipit_upload_attempts(
            attempts=attempts,
            reserve_file=reserve_file,
            reserve_headers=reserve_headers,
            body_file=body_file,
            cookies=cookies,
            image_path=abs_path,
            mime_type=mime_type,
            dimensions=dimensions,
            device_scale_factor=scale,
        )
        return SnipitUploadResult(
            url=f"{SNIPIT_WEB_BASE_URL}/{image_id}",
            shortlink=f"snipit/{image_id}",
            image_id=image_id,
            title=resolved_title,
            source_file=abs_path,
            mime_type=mime_type,
            size_bytes=size_bytes,
            transport=transport_name,
        )
