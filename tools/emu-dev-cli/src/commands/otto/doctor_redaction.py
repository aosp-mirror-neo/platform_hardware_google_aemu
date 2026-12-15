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

"""Secret redaction and leak checks for `emu-dev-cli otto doctor`."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from commands.otto.cli_tools import summarize_gob_curl_error_body
from core.errors import REDACTED_PLACEHOLDER, redact_sensitive_text

REDACTED = REDACTED_PLACEHOLDER

_SENSITIVE_FIELD_RE = re.compile(
    r"(csrf|token|secret|password|passwd|private_key|credential|authorization|cookie)",
    re.IGNORECASE,
)
_SENSITIVE_QUERY_KEYS: frozenset[str] = frozenset({
    "token",
    "access_token",
    "auth",
    "auth_token",
    "csrf",
    "csrftoken",
    "key",
    "api_key",
    "secret",
})
_URL_RE = re.compile(r"(?:https?|wss?)://[^\s\"'<>]+", re.IGNORECASE)
_QUERY_TOKEN_RE = re.compile(
    r"([?&](?:token|access_token|auth|auth_token|csrf|csrftoken|secret|api_key|key)=)"
    r"(?!<REDACTED>|%3CREDACTED%3E)[^&#\"'\s]+",
    re.IGNORECASE,
)
_OAUTH_TOKEN_RE = re.compile(r"\bya" r"29\.[A-Za-z0-9._-]{10,}")
_BEARER_RE = re.compile(r"(Bearer\s+)(?!<REDACTED>)[A-Za-z0-9._~+/=-]{8,}", re.I)
_PRIVATE_KEY_RE = re.compile(
    r"(?:"
    r'serialized_private_key\s*:\s*(?:"(?:[^"\\]|\\.)*(?:"|$)|\'(?:[^\'\\]|\\.)*(?:\'|$)|[^\s,}\]]+)'
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r")",
    re.IGNORECASE,
)
_OAUTH_FIELD_RE = re.compile(
    r"""(?:"oauth2_token"|'oauth2_token'|\boauth2_token)\s*:\s*"""
    r"""(?:"(?:[^"\\]|\\.)*(?:"|$)|'(?:[^'\\]|\\.)*(?:'|$)|[^\s,}\]]+)""",
    re.IGNORECASE,
)
_CSRF_FIELD_RE = re.compile(
    r"""(?:"jetskiCsrfToken"|'jetskiCsrfToken'|\bjetskiCsrfToken)\s*:\s*"""
    r"""(?:"(?:[^"\\]|\\.)*(?:"|$)|'(?:[^'\\]|\\.)*(?:'|$)|[^\s,}\]]+)""",
    re.IGNORECASE,
)
_SENSITIVE_HEADER_RE = re.compile(
    r"(?i)((?:proxy-authorization|authorization|x-codeium-csrf-token|x-xsrf-token|"
    r"x-csrftoken|set-cookie|cookie)\s*:\s*)"
    r"(?!<REDACTED>)[^\r\n\"']+",
)

_LEAK_DETECTORS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "jetskiCsrfToken",
        re.compile(
            r"""(?:"jetskiCsrfToken"|'jetskiCsrfToken'|\bjetskiCsrfToken)\s*:""",
            re.IGNORECASE,
        ),
    ),
    (
        "url_query_token",
        re.compile(
            r"[?&](?:token|access_token|auth|auth_token|csrf|csrftoken|secret|api_key|key)="
            r"(?!<REDACTED>|%3CREDACTED%3E)[^&#\"'\s]+",
            re.IGNORECASE,
        ),
    ),
    ("google_oauth_token", _OAUTH_TOKEN_RE),
    ("bearer_token", _BEARER_RE),
    (
        "private_key_material",
        re.compile(
            r"serialized_private_key|BEGIN\s+[A-Z ]*PRIVATE\s+KEY",
            re.IGNORECASE,
        ),
    ),
    (
        "oauth2_token_field",
        re.compile(
            r"""(?:"oauth2_token"|'oauth2_token'|\boauth2_token)\s*:""",
            re.IGNORECASE,
        ),
    ),
    (
        "sensitive_header",
        re.compile(
            r"(?i)\b(?:proxy-authorization|authorization|x-codeium-csrf-token|x-xsrf-token|"
            r"x-csrftoken|set-cookie|cookie)\s*:\s*"
            r"(?!<REDACTED>)[^\r\n\"'\s]+",
        ),
    ),
)


def scrub_url_tokens(url: str) -> str:
    """Replaces sensitive query parameters (e.g. `?token=`) in `url` with `<REDACTED>`."""
    if "?" not in url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return _QUERY_TOKEN_RE.sub(rf"\1{REDACTED}", url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if not pairs:
        return url
    changed = False
    scrubbed: list[tuple[str, str]] = []
    for key, val in pairs:
        if key.lower() in _SENSITIVE_QUERY_KEYS or _SENSITIVE_FIELD_RE.search(key):
            scrubbed.append((key, REDACTED))
            changed = True
        else:
            scrubbed.append((key, val))
    if not changed:
        return url
    new_query = urlencode(scrubbed, safe="<>")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def redact_text_secrets(text: str) -> str:
    """Scrubs URL/relative query tokens, auth/CSRF headers, OAuth tokens, and private keys."""
    if not text:
        return ""
    cleaned = _PRIVATE_KEY_RE.sub(REDACTED, text)
    cleaned = _CSRF_FIELD_RE.sub(REDACTED, cleaned)
    cleaned = _OAUTH_FIELD_RE.sub(REDACTED, cleaned)
    cleaned = _OAUTH_TOKEN_RE.sub(REDACTED, cleaned)
    cleaned = _SENSITIVE_HEADER_RE.sub(rf"\1{REDACTED}", cleaned)
    cleaned = redact_sensitive_text(cleaned)
    cleaned = _BEARER_RE.sub(rf"\1{REDACTED}", cleaned)
    cleaned = _URL_RE.sub(lambda m: scrub_url_tokens(m.group(0)), cleaned)
    cleaned = _QUERY_TOKEN_RE.sub(rf"\1{REDACTED}", cleaned)
    return cleaned


def sanitize_text_snippet(text: str, *, max_chars: int = 240) -> str:
    """Returns a single-line, secret-scrubbed diagnostic snippet."""
    cleaned = redact_text_secrets(text or "")
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        return stripped if len(stripped) <= max_chars else stripped[: max_chars - 3] + "..."
    return ""


def classify_gerrit_error_body(raw_body: str, *, host: str) -> str:
    """Classifies non-JSON `gob-curl` Gerrit `/a/accounts/self` error bodies cleanly."""
    cleaned = redact_text_secrets(raw_body or "")
    # Redact again after HTML entity decoding so encoded separators cannot hide secrets.
    detail = redact_text_secrets(summarize_gob_curl_error_body(cleaned))
    lowered = detail.lower()
    if "user has no gerrit account" in lowered:
        return f"Gerrit account unprovisioned on {host} ({detail})."
    if "host_not_found" in lowered or "not_found" in lowered:
        return (
            f"Gerrit host error on {host} ({detail}); "
            "check fleet.source_access.gerrit_host."
        )
    if "<title" in cleaned.lower():
        return (
            f"Gerrit /a/accounts/self returned HTML error on {host} ({detail}); "
            "check fleet.source_access.gerrit_host and gob-curl auth."
        )
    if detail == "empty response":
        detail = "empty/unauthenticated response"
    return f"Gerrit /a/accounts/self rejected or unprovisioned ({detail})"


def _redact_mapping(mapping: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for raw_key, value in mapping.items():
        key = str(raw_key)
        if _SENSITIVE_FIELD_RE.search(key):
            continue
        cleaned[key] = redact_marina_payload(value)
    return cleaned


def redact_marina_payload(obj: Any) -> Any:
    """Deep-copies a parsed Marina JSON structure, dropping/redacting all secrets.

    Specifically drops `jetskiCsrfToken` (and other sensitive keys) and scrubs
    any `?token=` query parameters from URLs such as `sidecars[].baseUrl`.
    """
    if isinstance(obj, Mapping):
        return _redact_mapping(obj)
    if isinstance(obj, (list, tuple)):
        return [redact_marina_payload(item) for item in obj]
    if isinstance(obj, str):
        return redact_text_secrets(obj)
    return obj


def find_secret_leaks(serialized_json: str) -> list[str]:
    """Scans serialized output JSON for residual secret patterns.

    Returns an empty list when safe to emit or publish; otherwise returns the
    list of triggered detector names.
    """
    hits: list[str] = []
    for name, pattern in _LEAK_DETECTORS:
        if pattern.search(serialized_json):
            hits.append(name)
    return hits
