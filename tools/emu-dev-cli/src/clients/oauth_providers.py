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
"""Credential probe sub-sources for `:emu_core` `clients.oauth`.

Internal module encapsulating all lazy subprocess, cookie-file, and HTTPS
refresh-token probes (`oneplatform/sso`, `sso_fallback_provider`, `oauth2l`,
Windows `git-authentication.config`, SSH remote `oauth2l`, direct ADC refresh,
and `gcloud`). Does not mutate `_cached_token` or `os.environ` and contains
zero `google.*` or Layer-2 `lib.*` imports.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
import getpass
import http.client
import json
import logging
import os
from pathlib import Path
import shlex
import ssl
from typing import Any, Final
import urllib.parse
import urllib.request

from clients import oauth_helpers as _oh
from core.actor_policy import (
    CredentialProbeRoots,
    PrincipalResolution,
    is_role_agent_principal,
    normalize_principal_name,
)
from core.errors import EmuCliError
from core.process import ProcessRunner

logger = logging.getLogger(__name__)

GOOGLE_OAUTH_TOKEN_URL: Final[str] = "https://oauth2.googleapis.com/token"
REMOTE_SSO_PATH_EXPORT: Final[str] = (
    "export PATH=$PATH:/google/data/ro/teams/oneplatform"
    ":~/go/bin:/usr/local/bin;")
_SSH_METACHARS: Final[str] = ";|&$`()<>\\'\"/%*?!"

SsoFallbackProvider = Callable[[str, list[str]], str | None]
SsoProviderSpec = SsoFallbackProvider | str | os.PathLike[str] | None


@dataclass(frozen=True)
class OAuthProbeContext:
    """Bundled parameters for one SSO/`oauth2l`/cookie/SSH probe pass."""

    runner: ProcessRunner
    scopes: tuple[str, ...]
    probe_roots: CredentialProbeRoots
    resolution: PrincipalResolution
    env: Mapping[str, str]
    platform_name: str
    os_name: str
    google_data_exists: bool
    is_tty: bool
    sso_fallback_provider: SsoProviderSpec
    getuser_fn: Callable[[], str]


def normalize_ssh_host(raw: str | None) -> str | None:
    """Validates an `[user@]host` SSH destination, rejecting unsafe chars."""
    if not raw:
        return None
    host = str(raw).strip()
    if not host or host.startswith("-") or _oh.has_unsafe_token_char(host):
        return None
    if "://" in host or host.count("@") > 1:
        return None
    user_part, sep, target_host = host.rpartition("@")
    if sep and (not user_part or user_part.startswith("-")):
        return None
    if not target_host or target_host.startswith("-"):
        return None
    if any(ch in _SSH_METACHARS for ch in host):
        return None
    return host


def build_ssh_host_list(
    principal_name: str | None,
    env: Mapping[str, str],
    *,
    is_verified_human: bool,
    is_tty: bool,
) -> list[str]:
    """Builds deduplicated remote gLinux SSH hosts for interactive humans."""
    if not is_verified_human or not is_tty or not principal_name:
        return []
    hosts: list[str] = []
    for var in ("GLINUX_HOST", "REMOTE_GLINUX_HOST"):
        cand = normalize_ssh_host(env.get(var))
        if cand and cand not in hosts:
            hosts.append(cand)
    default_host = normalize_ssh_host(f"{principal_name}.c.googlers.com")
    if default_host and default_host not in hosts:
        hosts.append(default_host)
    return hosts


def build_remote_oauth2l_commands(
    sso_email: str,
    scopes: Sequence[str],
) -> list[str]:
    """Builds shell-quoted remote `oauth2l --sso` invocation commands."""
    quoted_email = shlex.quote(sso_email)
    norm_scopes = _oh.normalize_scopes(scopes)
    quoted_scopes = " ".join(shlex.quote(s) for s in norm_scopes)
    suffix = f" {quoted_scopes}" if quoted_scopes else ""
    return [
        f"{REMOTE_SSO_PATH_EXPORT} oauth2l header --sso {quoted_email}{suffix}",
        f"{REMOTE_SSO_PATH_EXPORT} oauth2l fetch --sso {quoted_email}{suffix}",
    ]


def resolve_windows_cookie_username(
    principal_name: str | None,
    env: Mapping[str, str],
    *,
    os_name: str,
    getuser_fn: Callable[[], str] = getpass.getuser,
) -> str | None:
    """Resolves username for Windows `%LOCALAPPDATA%\\cookie-<user>.sso`."""
    raw_name: str | None
    if principal_name:
        raw_name = principal_name
    else:
        if os_name != "nt":
            return None
        raw_name = env.get("USERNAME")
        if not raw_name or not str(raw_name).strip():
            try:
                raw_name = getuser_fn()
            except (OSError, KeyError, RuntimeError, ImportError) as exc:
                logger.debug("Failed to resolve Windows username: %s", exc)
                return None
    if not raw_name:
        return None
    cleaned = str(raw_name).strip()
    if (not cleaned or cleaned in (".", "..") or
            any(ch in cleaned for ch in ("/", "\\", "\x00"))):
        return None
    return cleaned


def read_windows_sso_tokens(cookie_cfg_path: Path) -> list[str]:
    """Reads all valid `Authorization:` tokens from a Windows SSO config."""
    if not _oh.is_file_safe(cookie_cfg_path):
        return []
    try:
        text = cookie_cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.debug(
            "Ignored error reading Windows git-authentication.config: %s", exc)
        return []
    tokens: list[str] = []
    for line in text.splitlines():
        # Skip INI/gitconfig comment lines so disabled entries are never used.
        if line.lstrip().startswith(("#", ";")):
            continue
        if "Authorization:" not in line:
            continue
        raw = "Authorization:" + line.split("Authorization:", 1)[1]
        cleaned = _oh.clean_oauth_token(raw)
        if cleaned:
            tokens.append(cleaned)
    return tokens


def refresh_adc_file_token(
    adc_path: Path,
    *,
    urlopen: Callable[..., Any] | None = None,
    ssl_context: ssl.SSLContext | None = None,
    timeout_sec: float = _oh.DEFAULT_OAUTH_TIMEOUT_SEC,
) -> str | None:
    """Refreshes an `authorized_user` ADC file via Google's OAuth2 endpoint."""
    if not _oh.is_file_safe(adc_path):
        return None
    try:
        data = json.loads(adc_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("type") != "authorized_user":
            return None
        client_id = data.get("client_id")
        refresh_token = data.get("refresh_token")
        if not client_id or not refresh_token:
            return None
        client_secret = data.get("client_secret") or ""
        body = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request(GOOGLE_OAUTH_TOKEN_URL, data=body)
        ctx = _oh.get_ssl_context() if ssl_context is None else ssl_context
        open_fn = urllib.request.urlopen if urlopen is None else urlopen
        with open_fn(req, context=ctx, timeout=timeout_sec) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        return _oh.clean_oauth_token(payload.get("access_token"))
    except (OSError, UnicodeError, ValueError,
            http.client.HTTPException) as exc:
        logger.debug("Direct ADC file refresh failed: %s", exc)
        return None


def has_available_sso_provider(
    principal_name: str | None,
    probe_roots: CredentialProbeRoots,
    sso_fallback_provider: SsoProviderSpec,
) -> bool:
    """Returns True when an SSO binary or callback can run for `principal`."""
    if not principal_name:
        return False
    if _oh.is_file_safe(probe_roots.oneplatform_sso_bin):
        return True
    if sso_fallback_provider is None:
        return False
    if callable(sso_fallback_provider):
        return True
    return _oh.is_file_safe(Path(os.fspath(sso_fallback_provider)))


def run_token_command(
    runner: ProcessRunner,
    cmd: Sequence[str],
    *,
    timeout_sec: float = _oh.DEFAULT_OAUTH_TIMEOUT_SEC,
    label: str = "oauth_command",
) -> str | None:
    """Runs `cmd` via `runner` and extracts a validated token or `None`."""
    try:
        res = runner.run(list(cmd), check=False, timeout_sec=timeout_sec)
        if res.ok and res.stdout.strip():
            return _oh.extract_token_from_command_output(res.stdout)
    except (EmuCliError, OSError, RuntimeError, ValueError) as exc:
        logger.debug("Ignored error in %s: %s", label, exc)
    return None


def _resolve_effective_actor(
    ctx: OAuthProbeContext,) -> tuple[str | None, str | None, bool]:
    """Returns `(principal, sso_email, is_interactive_human)` for probes.

    Uses verified POSIX kernel UID identity when available; on interactive
    Windows workstations (`os_name == "nt"` and `is_tty`, where `os.getuid` is
    absent) falls back to a validated non-role-agent Windows username.
    """
    principal = ctx.resolution.principal_name
    if principal is not None:
        is_human = (not is_role_agent_principal(principal) and
                    ctx.resolution.is_verified_human and ctx.is_tty)
        return principal, ctx.resolution.email, is_human
    if (ctx.os_name == "nt" and ctx.is_tty and ctx.resolution.uid is None and
            not ctx.resolution.sudo_uid and
            not ctx.resolution.sudo_uid_malformed):
        win_user = resolve_windows_cookie_username(
            None,
            ctx.env,
            os_name=ctx.os_name,
            getuser_fn=ctx.getuser_fn,
        )
        if win_user is not None and not is_role_agent_principal(win_user):
            norm_win = normalize_principal_name(win_user)
            if norm_win:
                return norm_win, f"{norm_win}@google.com", True
            return None, None, True
    return None, None, False


def iter_sso_provider_tokens(ctx: OAuthProbeContext) -> Iterator[str]:
    """Yields tokens from `oneplatform/sso` and optional fallback provider."""
    _, sso_email, _ = _resolve_effective_actor(ctx)
    if not sso_email:
        return
    full_scopes = _oh.expand_oauth_scopes(ctx.scopes)
    sso_bin = ctx.probe_roots.oneplatform_sso_bin
    if sso_bin is not None and _oh.is_file_safe(sso_bin):
        cmd = [str(sso_bin), sso_email, *full_scopes]
        tok = run_token_command(ctx.runner, cmd, label="oneplatform_sso")
        if tok:
            yield tok

    provider = ctx.sso_fallback_provider
    if provider is None:
        return
    if callable(provider):
        tok = None
        try:
            raw = provider(sso_email, list(full_scopes))
            tok = _oh.clean_oauth_token(raw)
        except AssertionError:
            raise
        except Exception as exc:
            logger.debug("Ignored error in sso_fallback_provider: %s", exc)
        if tok:
            yield tok
        return

    provider_path = Path(os.fspath(provider))
    if not _oh.is_file_safe(provider_path):
        return
    if sso_bin is not None and _oh.paths_refer_to_same_file(
            provider_path, sso_bin):
        return
    cmd = [str(provider_path), sso_email, *full_scopes]
    tok = run_token_command(ctx.runner, cmd, label="sso_fallback_provider")
    if tok:
        yield tok


def _iter_local_oauth2l_tokens(ctx: OAuthProbeContext) -> Iterator[str]:
    _, sso_email, is_interactive_human = _resolve_effective_actor(ctx)
    norm_scopes = _oh.normalize_scopes(ctx.scopes)
    cmds: list[list[str]] = []
    if ctx.platform_name == "linux" and ctx.google_data_exists and sso_email:
        cmds.append(["oauth2l", "header", "--sso", sso_email, *norm_scopes])
        cmds.append(["oauth2l", "fetch", "--sso", sso_email, *norm_scopes])
    # Suppress bare 3LO oauth2l without a verified interactive human TTY so
    # headless Capsules, role agents, and CI never stall on browser/prompt wait.
    if is_interactive_human:
        cmds.append(["oauth2l", "header", *norm_scopes])
        cmds.append(["oauth2l", "fetch", *norm_scopes])
    for cmd in cmds:
        tok = run_token_command(ctx.runner, cmd, label="fetch_oauth2l_token")
        if tok:
            yield tok


def _iter_windows_cookie_tokens(ctx: OAuthProbeContext) -> Iterator[str]:
    win_user = resolve_windows_cookie_username(
        ctx.resolution.principal_name,
        ctx.env,
        os_name=ctx.os_name,
        getuser_fn=ctx.getuser_fn,
    )
    if win_user is None:
        return
    cookie_root = ctx.probe_roots.sso_cookie_dir
    if cookie_root is None:
        raw_local = str(ctx.env.get("LOCALAPPDATA") or "").strip()
        cookie_root = (Path(raw_local) if raw_local else
                       _oh.resolve_home_dir(ctx.env) / "AppData" / "Local")
    cfg_path = (cookie_root / f"cookie-{win_user}.sso" /
                "git-authentication.config")
    yield from read_windows_sso_tokens(cfg_path)


def _iter_ssh_oauth2l_tokens(ctx: OAuthProbeContext) -> Iterator[str]:
    principal, sso_email, is_interactive_human = _resolve_effective_actor(ctx)
    if not sso_email:
        return
    # Restrict remote SSH fallback strictly to verified interactive humans so
    # containers, headless CI, and Capsules never stall on 8s SSH timeouts.
    hosts = build_ssh_host_list(
        principal,
        ctx.env,
        is_verified_human=is_interactive_human,
        is_tty=ctx.is_tty,
    )
    if not hosts:
        return
    subcmds = build_remote_oauth2l_commands(sso_email, ctx.scopes)
    for host in hosts:
        for subcmd in subcmds:
            ssh_cmd = [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=4",
                "--",
                host,
                subcmd,
            ]
            tok = run_token_command(
                ctx.runner,
                ssh_cmd,
                timeout_sec=_oh.SSH_OAUTH_TIMEOUT_SEC,
                label="fetch_oauth2l_ssh",
            )
            if tok:
                yield tok


def iter_sso_and_oauth2l_tokens(ctx: OAuthProbeContext) -> Iterator[str]:
    """Yields candidate tokens from SSO, `oauth2l`, Windows cookies, and SSH."""
    yield from iter_sso_provider_tokens(ctx)
    yield from _iter_local_oauth2l_tokens(ctx)
    if ctx.platform_name == "win32":
        yield from _iter_windows_cookie_tokens(ctx)
    if ctx.platform_name == "darwin" or not ctx.google_data_exists:
        yield from _iter_ssh_oauth2l_tokens(ctx)


def run_gcloud_adc_token(runner: ProcessRunner) -> str | None:
    """Fetches the current ADC access token via `gcloud` if available."""
    cmd = ["gcloud", "auth", "application-default", "print-access-token"]
    return run_token_command(runner, cmd, label="gcloud_print_access_token")


__all__ = [
    "GOOGLE_OAUTH_TOKEN_URL",
    "OAuthProbeContext",
    "REMOTE_SSO_PATH_EXPORT",
    "SsoFallbackProvider",
    "SsoProviderSpec",
    "build_remote_oauth2l_commands",
    "build_ssh_host_list",
    "has_available_sso_provider",
    "iter_sso_and_oauth2l_tokens",
    "iter_sso_provider_tokens",
    "normalize_ssh_host",
    "read_windows_sso_tokens",
    "refresh_adc_file_token",
    "resolve_windows_cookie_username",
    "run_gcloud_adc_token",
    "run_token_command",
]
