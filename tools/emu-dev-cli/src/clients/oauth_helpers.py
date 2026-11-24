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
"""Token normalization, TLS CA fallback, TTY, and ADC/quota path helpers.

Internal `:emu_core` module consumed by `clients.oauth` and
`clients.oauth_providers`. Performs local filesystem checks and optional JSON
reads for quota-project / CA-bundle resolution, with zero subprocess, network,
`google.*`, or Layer-2 `lib.*` imports.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import json
import logging
import os
from pathlib import Path
import re
import ssl
import sys
from typing import Final

from core.actor_policy import CredentialProbeRoots

logger = logging.getLogger(__name__)

DEFAULT_QUOTA_PROJECT: Final[str] = "emulator-builds"
DEFAULT_CA_CERT_CANDIDATES: Final[tuple[str, ...]] = (
    "/etc/ssl/cert.pem",
    "/etc/pki/tls/cert.pem",
)
GOOGLE_OAUTH_SCOPE_PREFIX: Final[str] = "https://www.googleapis.com/auth/"
QUOTA_PROJECT_ENV_VARS: Final[tuple[str, ...]] = (
    "GOOGLE_CLOUD_QUOTA_PROJECT",
    "CLOUDSDK_CORE_PROJECT",
    "GOOGLE_CLOUD_PROJECT",
)
DEFAULT_OAUTH_ENV_VARS: Final[tuple[str, ...]] = (
    "BUGANIZER_TOKEN",
    "ANDROID_BUILD_TOKEN",
    "OAUTH2_TOKEN",
)
DEFAULT_OAUTH_TIMEOUT_SEC: Final[float] = 10.0
SSH_OAUTH_TIMEOUT_SEC: Final[float] = 8.0
RESET_OAUTH_TIMEOUT_SEC: Final[float] = 5.0

_BENIGN_LOG_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:warning|info|note|debug)\s*:",
    re.IGNORECASE,
)
_HEADER_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*\s*:",)


def is_file_safe(path: Path | None) -> bool:
    """Returns True when `path` is a regular file (or symlink to one)."""
    if path is None:
        return False
    try:
        return path.is_file()
    except OSError:
        return False


def path_exists_safe(path: Path | None) -> bool:
    """Returns True when `path` exists without raising on filesystem errors."""
    if path is None:
        return False
    try:
        return path.exists()
    except OSError:
        return False


def paths_refer_to_same_file(first: Path, second: Path) -> bool:
    """Compares two paths by resolved target without raising `OSError`."""
    try:
        return first.resolve() == second.resolve()
    except OSError:
        return False


def has_unsafe_token_char(text: str) -> bool:
    """Returns True when `text` contains whitespace, control chars, or DEL."""
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _is_error_text(text: str) -> bool:
    return text.startswith("Error") or text.lower().startswith("error:")


def clean_oauth_token(raw_token: str | None) -> str | None:
    """Normalizes a single-line OAuth2 or Basic token; rejects invalid values.

    Anchors `Authorization:`, `Bearer `, and `Basic ` strictly to the start of
    the line and rejects embedded CR/LF/control/whitespace characters so error
    messages and injected headers cannot leak substrings as valid tokens.
    """
    if not raw_token or not isinstance(raw_token, str):
        return None
    cleaned = raw_token.strip()
    if not cleaned or "\r" in cleaned or "\n" in cleaned:
        return None
    if _is_error_text(cleaned):
        return None
    if cleaned.startswith("Authorization:"):
        cleaned = cleaned[len("Authorization:"):].strip()
    if cleaned in ("Bearer", "Basic"):
        return None
    if cleaned.startswith("Bearer "):
        cleaned = cleaned[len("Bearer "):].strip()
    elif cleaned.startswith("Basic "):
        basic_b64 = cleaned[len("Basic "):].strip()
        if basic_b64 and not has_unsafe_token_char(basic_b64):
            return f"Basic {basic_b64}"
        return None
    if (not cleaned or cleaned in ("Bearer", "Basic") or
            _is_error_text(cleaned) or has_unsafe_token_char(cleaned)):
        return None
    return cleaned


def extract_token_from_command_output(stdout: str) -> str | None:
    """Extracts a validated token from `oauth2l`/`sso`/`gcloud` stdout.

    Single-line outputs are validated directly. Multi-line outputs reject any
    error line and any preceding header-like line (allowing only plain text
    banners or `WARNING:`/`INFO:`/`NOTE:`/`DEBUG:` diagnostic lines before the
    final token line).
    """
    if not stdout or not isinstance(stdout, str):
        return None
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        return None
    if len(lines) == 1:
        return clean_oauth_token(lines[0])
    if any(_is_error_text(line) for line in lines):
        return None
    for banner in lines[:-1]:
        if banner.startswith(("Authorization:", "Bearer ", "Basic ")):
            return None
        if banner in ("Bearer", "Basic"):
            return None
        if _HEADER_LINE_RE.match(
                banner) and not _BENIGN_LOG_LINE_RE.match(banner):
            return None
    return clean_oauth_token(lines[-1])


def normalize_rejected_tokens(
    rejected: Iterable[str] | None,) -> frozenset[str]:
    """Cleans an iterable of rejected token strings into a `frozenset`."""
    if not rejected:
        return frozenset()
    out: set[str] = set()
    for raw in rejected:
        cleaned = clean_oauth_token(raw)
        if cleaned:
            out.add(cleaned)
    return frozenset(out)


def normalize_scopes(scopes: Sequence[str]) -> list[str]:
    """Strips and drops empty/whitespace-only scope entries consistently."""
    return [str(s).strip() for s in scopes if str(s).strip()]


def expand_oauth_scopes(scopes: Sequence[str]) -> list[str]:
    """Expands short OAuth scope names to full `googleapis.com` URLs."""
    return [
        scope if scope.startswith("https://") else
        f"{GOOGLE_OAUTH_SCOPE_PREFIX}{scope}"
        for scope in normalize_scopes(scopes)
    ]


def default_is_tty_probe() -> bool:
    """Returns True iff `sys.stdin` is attached to an interactive TTY."""
    stream = sys.stdin
    if stream is None:
        return False
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except (OSError, ValueError):
        return False


def probe_is_tty(probe: Callable[[], bool] | None) -> bool:
    """Evaluates an optional TTY probe fail-closed (`False` on I/O errors)."""
    fn = default_is_tty_probe if probe is None else probe
    try:
        return bool(fn())
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug("TTY probe failed closed: %s", exc)
        return False


def resolve_home_dir(
    env: Mapping[str, str],
    home_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolves the user home directory from `env` or `Path.home()`."""
    if home_dir is not None:
        return Path(os.fspath(home_dir))
    raw_home = (str(env.get("HOME") or "").strip() or
                str(env.get("USERPROFILE") or "").strip())
    if raw_home:
        return Path(raw_home)
    try:
        return Path.home()
    except RuntimeError:
        return Path(".")


def get_ssl_context(
    ca_candidates: Sequence[str | os.PathLike[str]] | None = None,
) -> ssl.SSLContext:
    """Returns an SSL context configured with macOS/Linux standard CA certs."""
    ctx = ssl.create_default_context()
    if not ctx.get_ca_certs():
        candidates = (DEFAULT_CA_CERT_CANDIDATES
                      if ca_candidates is None else ca_candidates)
        for raw_ca in candidates:
            ca_path = Path(os.fspath(raw_ca))
            if is_file_safe(ca_path):
                try:
                    ctx.load_verify_locations(cafile=str(ca_path))
                    break
                except (OSError, ssl.SSLError) as exc:
                    logger.debug("Ignored error in get_ssl_context: %s", exc)
    return ctx


def resolve_default_adc_path(
    probe_roots: CredentialProbeRoots | None = None,
    *,
    env: Mapping[str, str] | None = None,
    os_name: str | None = None,
    home_dir: str | os.PathLike[str] | None = None,
) -> str:
    """Returns the platform-resolved path to Application Default Credentials."""
    active_env = os.environ if env is None else env
    allow_env = (True if probe_roots is None else
                 probe_roots.allow_env_credential_paths)
    if allow_env:
        raw_adc = active_env.get("GOOGLE_APPLICATION_CREDENTIALS")
        if raw_adc and str(raw_adc).strip():
            return str(raw_adc).strip()
    if probe_roots is not None and probe_roots.adc_credentials_path is not None:
        return str(probe_roots.adc_credentials_path)
    home = resolve_home_dir(active_env, home_dir=home_dir)
    posix_adc = (home / ".config" / "gcloud" /
                 "application_default_credentials.json")
    effective_os = os.name if os_name is None else os_name
    if effective_os == "nt":
        raw_appdata = str(active_env.get("APPDATA") or "").strip()
        appdata = (Path(raw_appdata) if raw_appdata else home / "AppData" /
                   "Roaming")
        win_adc = appdata / "gcloud" / "application_default_credentials.json"
        # Fall back to the POSIX `~/.config/gcloud` path when it is the only
        # file present (supports Git Bash / MSYS2 gcloud layouts on Windows).
        if path_exists_safe(win_adc) or not path_exists_safe(posix_adc):
            return str(win_adc)
    return str(posix_adc)


def get_quota_project(
    probe_roots: CredentialProbeRoots | None = None,
    *,
    env: Mapping[str, str] | None = None,
    os_name: str | None = None,
    home_dir: str | os.PathLike[str] | None = None,
) -> str:
    """Resolves quota project from env vars or ADC, defaulting gracefully."""
    active_env = os.environ if env is None else env
    for var in QUOTA_PROJECT_ENV_VARS:
        raw_val = active_env.get(var)
        if raw_val and str(raw_val).strip():
            return str(raw_val).strip()
    adc_path = Path(
        resolve_default_adc_path(
            probe_roots,
            env=active_env,
            os_name=os_name,
            home_dir=home_dir,
        ))
    if is_file_safe(adc_path):
        try:
            data = json.loads(adc_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                project_id = data.get("quota_project_id")
                if isinstance(project_id, str) and project_id.strip():
                    return project_id.strip()
        except (OSError, UnicodeError, ValueError) as exc:
            logger.debug("Ignored error in get_quota_project: %s", exc)
    return DEFAULT_QUOTA_PROJECT


__all__ = [
    "DEFAULT_CA_CERT_CANDIDATES",
    "DEFAULT_OAUTH_ENV_VARS",
    "DEFAULT_OAUTH_TIMEOUT_SEC",
    "DEFAULT_QUOTA_PROJECT",
    "GOOGLE_OAUTH_SCOPE_PREFIX",
    "QUOTA_PROJECT_ENV_VARS",
    "RESET_OAUTH_TIMEOUT_SEC",
    "SSH_OAUTH_TIMEOUT_SEC",
    "clean_oauth_token",
    "default_is_tty_probe",
    "expand_oauth_scopes",
    "extract_token_from_command_output",
    "get_quota_project",
    "get_ssl_context",
    "has_unsafe_token_char",
    "is_file_safe",
    "normalize_rejected_tokens",
    "normalize_scopes",
    "path_exists_safe",
    "paths_refer_to_same_file",
    "probe_is_tty",
    "resolve_default_adc_path",
    "resolve_home_dir",
]
