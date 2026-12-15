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

"""Pure string/JSON/header helpers shared by `lib.corp_sso` and media uploaders."""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
from typing import Any

XSRF_COOKIE_NAMES: frozenset[str] = frozenset(
    {"xsrf-token", "xsrftoken", "csrf-token", "csrftoken"}
)

SSO_INTERCEPT_MARKERS: tuple[str, ...] = (
    "sso-authentication-errors",
    "login.corp.google.com",
    "Single Sign On",
    "/_ah/conflogin",
    "accounts.google.com",
)

XSSI_PREFIX = ")]}'"
DEFAULT_MAX_ERROR_SNIPPET_CHARS = 200


def is_sso_intercept(raw_text: str) -> bool:
    """Returns True if `raw_text` looks like a corporate SSO HTML login redirect."""
    return bool(raw_text) and any(
        marker in raw_text for marker in SSO_INTERCEPT_MARKERS
    )


def parse_corp_json_object(raw_text: str) -> dict[str, Any] | None:
    """Strips optional XSSI prefix and parses a non-SSO-intercepted JSON dict."""
    if not raw_text or is_sso_intercept(raw_text):
        return None
    cleaned = raw_text.lstrip()
    if cleaned.startswith(XSSI_PREFIX):
        cleaned = cleaned[len(XSSI_PREFIX) :].lstrip()
    try:
        parsed = json.loads(cleaned)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def apply_xsrf_headers(headers: dict[str, str], cookies: dict[str, str]) -> None:
    """Populates `X-XSRF-Token` and `X-CSRFToken` from `cookies` when present."""
    for name, val in cookies.items():
        if name.lower() in XSRF_COOKIE_NAMES and val:
            headers["X-XSRF-Token"] = val
            headers["X-CSRFToken"] = val
            break


def redact_sensitive_text(text: str) -> str:
    """Scrubs upload tokens, cookies, auth headers, and XSRF secrets from diagnostics."""
    if not text:
        return ""
    scrubbed = re.sub(
        r"/_ah/upload/[^/?#\s\"']+", "/_ah/upload/<redacted-token>", text
    )
    scrubbed = re.sub(
        r"(?i)(upload_id|access_token|auth_token)=[^&#\s\"']+",
        r"\1=<redacted>",
        scrubbed,
    )
    scrubbed = re.sub(
        r"(?i)Authorization\s*:\s*(?:[A-Za-z]+\s+)?[^\s|;&\"']+",
        "Authorization: <redacted>",
        scrubbed,
    )
    scrubbed = re.sub(
        r"(?i)(X-XSRF-Token|X-CSRFToken)\s*:\s*[^|;&\s\"']+",
        r"\1: <redacted>",
        scrubbed,
    )
    scrubbed = re.sub(
        r"(?i)((?:__Secure-|__Host-)[A-Za-z0-9_.-]+|[A-Z0-9_]*SID|SSO|GSSO|upxsrf|[A-Za-z0-9_-]*token)=[^|;&\s\"']+",
        r"\1=<redacted>",
        scrubbed,
    )
    return scrubbed


def summarize_gosso_failures(
    gosso_runs: list[subprocess.CompletedProcess[str]],
    max_chars: int = DEFAULT_MAX_ERROR_SNIPPET_CHARS,
) -> str:
    """Formats the most recent non-zero or stderr-emitting `gosso` run for errors."""
    for res in reversed(gosso_runs):
        snippet = redact_sensitive_text(
            (res.stderr or res.stdout or "").strip()[:max_chars]
        )
        if res.returncode != 0 or snippet:
            detail = f": {snippet}" if snippet else ""
            return f"exit {res.returncode}{detail}"
    return "cookie jar remained empty"


def get_platform_auth_hint(system_name: str | None = None) -> str:
    """Returns OS-specific installation and authentication guidance for `gosso`."""
    sys_lower = (system_name or platform.system()).lower()
    if sys_lower == "darwin":
        return (
            "On gMac: install gosso via `sudo mule install gosso` and refresh "
            "BeyondCorp credentials via `gcert` or `uplink-helper login`."
        )
    if sys_lower == "windows":
        return (
            "On gWindows: install gosso via `googet install gosso` "
            "(C:\\Program Files\\Google\\gosso\\gosso.exe) and refresh SSO via `gcert`."
        )
    return (
        "On gLinux: ensure `/google/bin/releases/gosso/gosso` is accessible "
        "(or run `sudo apt install gosso`) and refresh SSO via `gcert`."
    )


def build_media_dry_run_payload(
    *,
    action: str,
    abs_path: str,
    mime_type: str,
    size_bytes: int,
    resolved_title: str,
    diag: dict[str, Any],
    auth_hint: str,
    json_mode: bool,
    extra_fields: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Builds `(payload, is_error)` for `--dry-run` media upload commands."""
    has_gosso = bool(diag.get("gosso_bin"))
    basename = os.path.basename(abs_path)
    summary = (
        f"Validated {basename} ({mime_type}, {size_bytes} bytes); "
        f"ready to upload via {', '.join(diag['transports'])}"
        if has_gosso
        else f"Validated {basename}, but `gosso` was not found. {auth_hint}"
    )
    payload: dict[str, Any] = {
        "status": "success" if has_gosso else "error",
        "action": action,
        "dry_run": True,
        "summary": summary,
        "title": resolved_title,
    }
    if extra_fields:
        payload.update(extra_fields)
    payload.update(
        {
            "source_file": abs_path,
            "mime_type": mime_type,
            "size_bytes": size_bytes,
            "platform": diag["platform"],
            "gosso_bin": diag["gosso_bin"] or "missing",
            "available_transports": (
                diag["transports"] if json_mode else ", ".join(diag["transports"])
            ),
            "exit_code": 0 if has_gosso else 1,
        }
    )
    return payload, not has_gosso
