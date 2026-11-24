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
"""Reusable OAuth2 token management module for `:emu_core` and `emu-dev-cli`.

All subprocess execution routes through injected `ProcessRunner`, principal
discovery delegates strictly to `core.actor_policy.resolve_host_principal` and
`is_role_agent_principal`, filesystem probing uses `CredentialProbeRoots`, and
candidate iteration (`iter_candidate_tokens`) never mutates `_cached_token` or
`env` (it lazily invokes read-only subprocess/HTTP credential probes).
"""

from __future__ import annotations

from collections.abc import (Callable, Iterator, MutableMapping, Sequence, Set
                             as AbstractSet)
import getpass
import logging
import os
from pathlib import Path
import sys
from typing import Any

from clients import oauth_helpers as _oh
from clients import oauth_providers as _op
from clients.oauth_helpers import (DEFAULT_QUOTA_PROJECT, get_quota_project,
                                   get_ssl_context, resolve_default_adc_path)
from clients.oauth_providers import SsoFallbackProvider, SsoProviderSpec
from core.actor_policy import (CredentialProbeRoots, PrincipalResolution,
                               UidLookup, UidProvider, resolve_host_principal)
from core.errors import EmuCliError
from core.process import ProcessRunner, SubprocessRunner

logger = logging.getLogger(__name__)


def _load_google_auth_token(
    scopes: Sequence[str],
    *,
    adc_path: Path | None = None,
    allow_default: bool = True,
) -> str | None:
    """Attempts ADC resolution using the optional `google.auth` library."""
    if adc_path is None and not allow_default:
        return None
    import google.auth
    from google.auth.transport.requests import Request

    if adc_path is not None:
        if not _oh.is_file_safe(adc_path):
            return None
        credentials, _ = google.auth.load_credentials_from_file(
            str(adc_path), scopes=list(scopes))
    else:
        credentials, _ = google.auth.default(scopes=list(scopes))
    credentials.refresh(Request())
    token = getattr(credentials, "token", None)
    return str(token) if token else None


class OAuthTokenManager:
    """Hardened OAuth2 token manager with scoped caching and eviction safety.

    Resolves candidate tokens across explicit arguments, in-memory cache,
    configured environment variables, SSO providers (`/google/data/.../sso`,
    injected `sso_fallback_provider`, `oauth2l`), Windows SSO cookies,
    interactive SSH fallback, and Application Default Credentials (ADC).
    """

    DEFAULT_SCOPES: list[str] = [
        "https://www.googleapis.com/auth/buganizer",
        "https://www.googleapis.com/auth/androidbuild.internal",
    ]

    def __init__(
        self,
        scopes: Sequence[str] | None = None,
        env_vars: Sequence[str] | None = None,
        *,
        runner: ProcessRunner | None = None,
        probe_roots: CredentialProbeRoots | None = None,
        sso_fallback_provider: SsoProviderSpec = None,
        env: MutableMapping[str, str] | None = None,
        platform_name: str | None = None,
        os_name: str | None = None,
        uid_provider: UidProvider | None = None,
        uid_lookup: UidLookup | None = None,
        google_auth_loader: Callable[[list[str]], str | None] | None = None,
        urlopen: Callable[..., Any] | None = None,
        getuser_fn: Callable[[], str] | None = None,
    ) -> None:
        """Initializes `OAuthTokenManager`.

        Args:
            scopes: OAuth2 scopes (`None` selects `DEFAULT_SCOPES`; `[]` keeps
                empty scope list).
            env_vars: Environment variable names checked in priority order
                (`None` selects `DEFAULT_OAUTH_ENV_VARS`; `[]` disables env
                lookup/writes).
            runner: Optional `ProcessRunner` for `oauth2l`, `sso`, `gcloud`,
                and `ssh` invocations (defaults to `SubprocessRunner`).
            probe_roots: Optional `CredentialProbeRoots` for SSO binary,
                `/google/data`, ADC, cookie directory, and `is_tty_probe`.
            sso_fallback_provider: Optional callable `(email, full_scopes) ->
                token` or path to an SSO CLI executable, checked independently
                of `/google/data`.
            env: Optional environment mapping (defaults to live `os.environ`).
            platform_name: Optional `sys.platform` override. When supplied with
                `os_name=None`, `_effective_os_name()` derives `"nt"` for
                `"win32"` and `"posix"` otherwise.
            os_name: Optional `os.name` override (`"nt"` or `"posix"`).
            uid_provider: Optional kernel UID provider forwarded to
                `resolve_host_principal`.
            uid_lookup: Optional UID-to-username lookup forwarded to
                `resolve_host_principal`.
            google_auth_loader: Optional callback replacing `google.auth`
                lookup during ADC resolution.
            urlopen: Optional URL opener replacing `urllib.request.urlopen`
                during direct ADC `authorized_user` token refresh.
            getuser_fn: Optional fallback replacing `getpass.getuser` for
                Windows `%LOCALAPPDATA%\\cookie-<user>.sso` lookup.
        """
        self.scopes: list[str] = (list(self.DEFAULT_SCOPES)
                                  if scopes is None else list(scopes))
        self.env_vars: list[str] = (list(_oh.DEFAULT_OAUTH_ENV_VARS)
                                    if env_vars is None else list(env_vars))
        self._runner: ProcessRunner = (SubprocessRunner()
                                       if runner is None else runner)
        self._probe_roots: CredentialProbeRoots = (
            CredentialProbeRoots() if probe_roots is None else probe_roots)
        self._sso_fallback_provider: SsoProviderSpec = sso_fallback_provider
        self._env = env
        self._platform_name = platform_name
        self._os_name = os_name
        self._uid_provider = uid_provider
        self._uid_lookup = uid_lookup
        self._google_auth_loader = google_auth_loader
        self._urlopen = urlopen
        self._getuser_fn = getpass.getuser if getuser_fn is None else getuser_fn
        self._cached_token: str | None = None
        self._rejected_tokens: set[str] = set()

    @property
    def runner(self) -> ProcessRunner:
        """Returns the injected `ProcessRunner`."""
        return self._runner

    @property
    def probe_roots(self) -> CredentialProbeRoots:
        """Returns the active `CredentialProbeRoots`."""
        return self._probe_roots

    @property
    def rejected_tokens(self) -> frozenset[str]:
        """Returns an immutable snapshot of instance-evicted token values."""
        return frozenset(self._rejected_tokens)

    def _active_env(self) -> MutableMapping[str, str]:
        return os.environ if self._env is None else self._env

    def _effective_platform(self) -> str:
        return sys.platform if self._platform_name is None else self._platform_name

    def _effective_os_name(self) -> str:
        if self._os_name is not None:
            return self._os_name
        if self._platform_name is not None:
            return "nt" if self._platform_name == "win32" else "posix"
        return os.name

    def _cache_env_var_name(self) -> str | None:
        if not self.env_vars:
            return None
        # Prefer `OAUTH2_TOKEN` when present so default managers share the
        # canonical token variable; scoped managers write only `env_vars[0]`.
        if "OAUTH2_TOKEN" in self.env_vars:
            return "OAUTH2_TOKEN"
        return self.env_vars[0]

    def _resolve_principal(self) -> PrincipalResolution:
        return resolve_host_principal(
            env=self._active_env(),
            uid_provider=self._uid_provider,
            uid_lookup=self._uid_lookup,
        )

    def _should_prioritize_sso(
        self,
        principal_name: str | None,
        google_data_exists: bool,
    ) -> bool:
        # GCS `devstorage` buckets require corp SSO ahead of ADC to avoid
        # public/expired workstation ADC tokens blocking internal buckets.
        if any("devstorage" in scope for scope in self.scopes):
            return True
        has_internal = any(("androidbuild.internal" in s or "buganizer" in s)
                           for s in self.scopes)
        if not has_internal:
            return False
        if _op.has_available_sso_provider(principal_name, self._probe_roots,
                                          self._sso_fallback_provider):
            return True
        return self._effective_platform() == "linux" and google_data_exists

    def _is_rejected(self, tok: str, extra: AbstractSet[str]) -> bool:
        return tok in self._rejected_tokens or tok in extra

    @staticmethod
    def clean_token(raw_token: str | None) -> str | None:
        """Normalizes a single-line OAuth2/Basic token; rejects invalid input."""
        return _oh.clean_oauth_token(raw_token)

    def save_cached_token(self, token: str) -> None:
        """Caches a validated token in instance memory and its scoped env var."""
        cleaned = self.clean_token(token)
        if not cleaned or cleaned in self._rejected_tokens:
            return
        self._cached_token = cleaned
        target_var = self._cache_env_var_name()
        if target_var is not None:
            self._active_env()[target_var] = cleaned

    def evict_rejected_token(self, token: str | None) -> bool:
        """Marks `token` rejected without mutating `os.environ`."""
        cleaned = self.clean_token(token)
        if not cleaned:
            return False
        # Leave configured `env_vars` untouched in `env` so sibling managers
        # sharing the process environment do not suffer cross-eviction.
        self._rejected_tokens.add(cleaned)
        if (self._cached_token is not None and
                self.clean_token(self._cached_token) == cleaned):
            self._cached_token = None
        return True

    def get_token_from_env(
            self,
            rejected: AbstractSet[str] = frozenset(),
    ) -> str | None:
        """Checks configured env vars for a valid, non-rejected OAuth2 token."""
        extra = _oh.normalize_rejected_tokens(rejected)
        active_env = self._active_env()
        for var in self.env_vars:
            val = active_env.get(var)
            cleaned = self.clean_token(val) if val else None
            if cleaned and not self._is_rejected(cleaned, extra):
                return cleaned
        return None

    def _build_probe_context(
        self,
        resolution: PrincipalResolution,
        google_data_exists: bool,
    ) -> _op.OAuthProbeContext:
        return _op.OAuthProbeContext(
            runner=self._runner,
            scopes=tuple(self.scopes),
            probe_roots=self._probe_roots,
            resolution=resolution,
            env=self._active_env(),
            platform_name=self._effective_platform(),
            os_name=self._effective_os_name(),
            google_data_exists=google_data_exists,
            is_tty=_oh.probe_is_tty(self._probe_roots.is_tty_probe),
            sso_fallback_provider=self._sso_fallback_provider,
            getuser_fn=self._getuser_fn,
        )

    def _iter_sso_tokens(
        self,
        extra: AbstractSet[str] = frozenset(),
        *,
        resolution: PrincipalResolution | None = None,
        google_data_exists: bool | None = None,
    ) -> Iterator[str]:
        res_info = (self._resolve_principal()
                    if resolution is None else resolution)
        gd_ok = (_oh.path_exists_safe(self._probe_roots.google_data_dir)
                 if google_data_exists is None else google_data_exists)
        probe_ctx = self._build_probe_context(res_info, gd_ok)
        for tok in _op.iter_sso_and_oauth2l_tokens(probe_ctx):
            if not self._is_rejected(tok, extra):
                yield tok

    def _iter_adc_tokens(
            self,
            extra: AbstractSet[str] = frozenset(),
    ) -> Iterator[str]:
        adc_path = Path(
            resolve_default_adc_path(self._probe_roots,
                                     env=self._active_env(),
                                     os_name=self._effective_os_name()))
        norm_scopes = _oh.normalize_scopes(self.scopes)
        cleaned: str | None = None
        try:
            if self._google_auth_loader is not None:
                cleaned = self.clean_token(
                    self._google_auth_loader(norm_scopes))
            else:
                isolated = (self._probe_roots.adc_credentials_path is not None
                            or
                            not self._probe_roots.allow_env_credential_paths or
                            self._env is not None)
                if not isolated:
                    cleaned = self.clean_token(
                        _load_google_auth_token(norm_scopes))
                elif self._urlopen is None and _oh.is_file_safe(adc_path):
                    cleaned = self.clean_token(
                        _load_google_auth_token(norm_scopes,
                                                adc_path=adc_path,
                                                allow_default=False))
        except AssertionError:
            raise
        except Exception as exc:
            logger.debug("google.auth ADC resolution note: %s", exc)
        if cleaned and not self._is_rejected(cleaned, extra):
            yield cleaned

        refreshed = _op.refresh_adc_file_token(adc_path, urlopen=self._urlopen)
        if refreshed and not self._is_rejected(refreshed, extra):
            yield refreshed

        gcloud_tok = _op.run_gcloud_adc_token(self._runner)
        if gcloud_tok and not self._is_rejected(gcloud_tok, extra):
            yield gcloud_tok

    def _iter_unvalidated_tokens_norm(
        self,
        extra: frozenset[str],
    ) -> Iterator[str]:
        seen: set[str] = set()
        resolution = self._resolve_principal()
        gd_ok = _oh.path_exists_safe(self._probe_roots.google_data_dir)
        order = (("sso", "adc") if self._should_prioritize_sso(
            resolution.principal_name, gd_ok) else ("adc", "sso"))
        for kind in order:
            stream = (self._iter_sso_tokens(
                extra, resolution=resolution, google_data_exists=gd_ok)
                      if kind == "sso" else self._iter_adc_tokens(extra))
            for tok in stream:
                if tok not in seen:
                    seen.add(tok)
                    yield tok

    def _iter_unvalidated_tokens(
            self,
            rejected: AbstractSet[str] = frozenset(),
    ) -> Iterator[str]:
        """Yields distinct non-rejected sub-source tokens without caching."""
        yield from self._iter_unvalidated_tokens_norm(
            _oh.normalize_rejected_tokens(rejected))

    def iter_candidate_tokens(
        self,
        rejected: AbstractSet[str] = frozenset(),
        *,
        user_token: str | None = None,
    ) -> Iterator[str]:
        """Yields distinct non-rejected tokens without mutating cache or env."""
        extra = _oh.normalize_rejected_tokens(rejected)
        seen: set[str] = set()

        def _accept(raw: str | None) -> str | None:
            cleaned = self.clean_token(raw)
            if not cleaned or cleaned in seen or self._is_rejected(
                    cleaned, extra):
                return None
            seen.add(cleaned)
            return cleaned

        for raw in (user_token, self._cached_token):
            tok = _accept(raw) if raw else None
            if tok is not None:
                yield tok

        active_env = self._active_env()
        for var in self.env_vars:
            raw_val = active_env.get(var)
            tok = _accept(raw_val) if raw_val else None
            if tok is not None:
                yield tok

        for tok in self._iter_unvalidated_tokens_norm(extra):
            if tok not in seen:
                seen.add(tok)
                yield tok

    def fetch_adc_token(
            self,
            rejected: AbstractSet[str] = frozenset(),
    ) -> str | None:
        """Fetches the first non-rejected ADC token without caching it."""
        extra = _oh.normalize_rejected_tokens(rejected)
        return next(self._iter_adc_tokens(extra), None)

    def fetch_oauth2l_token(
            self,
            rejected: AbstractSet[str] = frozenset(),
    ) -> str | None:
        """Fetches the first non-rejected SSO/`oauth2l`/SSH token."""
        extra = _oh.normalize_rejected_tokens(rejected)
        return next(self._iter_sso_tokens(extra), None)

    def acquire_token(self, user_token: str | None = None) -> str | None:
        """Resolves a non-rejected token and persists acquired sub-source hits."""
        for label, raw in (("user argument", user_token), ("in-memory cache",
                                                           self._cached_token)):
            cleaned = self.clean_token(raw) if raw else None
            if cleaned and cleaned not in self._rejected_tokens:
                logger.debug("Acquired OAuth2 token from %s", label)
                return cleaned

        env_token = self.get_token_from_env()
        if env_token:
            logger.debug("Acquired OAuth2 token from environment variable")
            return env_token

        for token in self._iter_unvalidated_tokens_norm(frozenset()):
            logger.debug("Acquired OAuth2 token from credential sub-source")
            self.save_cached_token(token)
            return token

        logger.debug("No OAuth2 token could be acquired")
        return None

    def get_token(
        self,
        user_token: str | None = None,
        force_refresh: bool = False,
    ) -> str | None:
        """Acquires a token, optionally refreshing scoped caches first."""
        if force_refresh:
            self._cached_token = None
            active_env = self._active_env()
            for var in self.env_vars:
                active_env.pop(var, None)
            # Only reset the shared `oauth2l` cache for managers using
            # `OAUTH2_TOKEN`; scoped managers must not wipe host caches.
            if "OAUTH2_TOKEN" in self.env_vars:
                try:
                    self._runner.run(
                        ["oauth2l", "reset"],
                        check=False,
                        timeout_sec=_oh.RESET_OAUTH_TIMEOUT_SEC,
                    )
                except (EmuCliError, OSError, RuntimeError, ValueError) as exc:
                    logger.debug("Ignored error in get_token reset: %s", exc)
        return self.acquire_token(user_token=user_token)


__all__ = [
    "DEFAULT_QUOTA_PROJECT",
    "OAuthTokenManager",
    "SsoFallbackProvider",
    "SsoProviderSpec",
    "get_quota_project",
    "get_ssl_context",
    "resolve_default_adc_path",
]
