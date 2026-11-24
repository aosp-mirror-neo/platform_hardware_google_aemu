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
"""Injectable LOAS2/SSO/LFA/`~/.gitcookies` credential probes (`:emu_core`).

Never inspects `/var/run/loas/` (holds only root's `loasd.pid`) and never
stores secret cookie or credential RHS bytes. Callers should import via
`core.actor_policy`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import tempfile
from typing import Final

from core.actor_principal import (
    is_engineering_agent_principal,
    is_role_agent_principal,
    normalize_principal_name,
)

ENV_LOAS2_CORP_CREDENTIALS: Final[str] = "GOOGLE_LOAS2_CORP_CREDENTIALS_PATH"
ENV_LOAS2_PROD_CREDENTIALS: Final[str] = "GOOGLE_LOAS2_PROD_CREDENTIALS_PATH"

DEFAULT_LOAS_CRED_CACHE_DIRS: Final[tuple[Path, ...]] = (
    Path("/run/credentials-cache"),
    Path("/var/run/credentials-cache"),
)
DEFAULT_LOAS_CCACHE_DIRS: Final[tuple[Path, ...]] = (Path("/run/ccache"),)
DEFAULT_SSO_CCACHE_DIRS: Final[tuple[Path, ...]] = (Path("/var/run/ccache"),)
DEFAULT_CAPSULE_LFA_ROLE_FILE: Final[Path] = Path("/var/lib/capsule/lfa_role")
DEFAULT_ONEPLATFORM_SSO_BIN: Final[Path] = Path(
    "/google/data/ro/teams/oneplatform/sso")
DEFAULT_GOOGLE_DATA_DIR: Final[Path] = Path("/google/data")

MAX_LFA_ROLE_BYTES: Final[int] = 1024
MAX_GITCOOKIES_BYTES: Final[int] = 262_144

_LOAS_SUFFIXES: Final[tuple[str, ...]] = (
    ".loas2credentials",
    ".ccache",
    ".cookie",
    ".cred",
)
_GITCOOKIE_LHS_RE: Final[re.Pattern[str]] = re.compile(
    r"\Agit-([a-z0-9][a-z0-9._-]{0,127}?)\.(?:corp\.)?google\.com\Z",
    re.IGNORECASE,
)


def _coerce_paths(paths: Sequence[str | os.PathLike[str]]) -> tuple[Path, ...]:
    return tuple(Path(os.fspath(p)) for p in paths)


def _coerce_opt_path(raw: str | os.PathLike[str] | None) -> Path | None:
    return None if raw is None else Path(os.fspath(raw))


@dataclass(frozen=True)
class CredentialProbeRoots:
    """Injectable filesystem locations for credential and OAuth probing.

    `oneplatform_sso_bin`, `google_data_dir`, `adc_credentials_path`,
    `sso_cookie_dir`, and `is_tty_probe` are ignored by `probe_credentials()`
    and reserved for `OAuthTokenManager` (CL 2a-1).
    """

    loas_credentials_cache_dirs: tuple[Path, ...] = DEFAULT_LOAS_CRED_CACHE_DIRS
    loas_ccache_dirs: tuple[Path, ...] = DEFAULT_LOAS_CCACHE_DIRS
    tmp_dir: Path | None = None
    sso_ccache_dirs: tuple[Path, ...] = DEFAULT_SSO_CCACHE_DIRS
    capsule_lfa_role_file: Path | None = DEFAULT_CAPSULE_LFA_ROLE_FILE
    gitcookies_path: Path | None = None
    oneplatform_sso_bin: Path | None = DEFAULT_ONEPLATFORM_SSO_BIN
    google_data_dir: Path | None = DEFAULT_GOOGLE_DATA_DIR
    adc_credentials_path: Path | None = None
    sso_cookie_dir: Path | None = None
    allow_env_credential_paths: bool = True
    is_tty_probe: Callable[[], bool] | None = None

    def __post_init__(self) -> None:
        for attr in ("loas_credentials_cache_dirs", "loas_ccache_dirs",
                     "sso_ccache_dirs"):
            object.__setattr__(self, attr, _coerce_paths(getattr(self, attr)))
        for attr in ("tmp_dir", "capsule_lfa_role_file", "gitcookies_path",
                     "oneplatform_sso_bin", "google_data_dir",
                     "adc_credentials_path", "sso_cookie_dir"):
            object.__setattr__(self, attr, _coerce_opt_path(getattr(self,
                                                                    attr)))

    @classmethod
    def default(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        home_dir: str | os.PathLike[str] | None = None,
    ) -> CredentialProbeRoots:
        """Builds production probe roots matching gLinux/macOS/Capsule hosts."""
        active_env = os.environ if env is None else env
        raw_tmp = (str(active_env.get("TMPDIR") or "").strip() or
                   str(active_env.get("TEMP") or "").strip() or
                   str(active_env.get("TMP") or "").strip())
        tmp_path: Path | None
        if raw_tmp:
            tmp_path = Path(raw_tmp)
        else:
            try:
                tmp_path = Path(tempfile.gettempdir())
            except OSError:
                tmp_path = None
        resolved_home: Path | None
        raw_home = (str(active_env.get("HOME") or "").strip() or
                    str(active_env.get("USERPROFILE") or "").strip())
        if home_dir is not None:
            resolved_home = Path(os.fspath(home_dir))
        elif raw_home:
            resolved_home = Path(raw_home)
        else:
            try:
                resolved_home = Path.home()
            except RuntimeError:
                resolved_home = None
        cookies = resolved_home / ".gitcookies" if resolved_home else None
        return cls(tmp_dir=tmp_path, gitcookies_path=cookies)

    @classmethod
    def for_testing(
        cls,
        root_dir: str | os.PathLike[str],
        *,
        is_tty_probe: Callable[[], bool] | None = None,
        allow_env_credential_paths: bool = True,
    ) -> CredentialProbeRoots:
        """Builds hermetic probe roots located strictly inside `root_dir`."""
        base = Path(os.fspath(root_dir))
        return cls(
            loas_credentials_cache_dirs=(base / "run_credentials_cache",
                                         base / "var_run_credentials_cache"),
            loas_ccache_dirs=(base / "run_ccache",),
            tmp_dir=base / "tmp",
            sso_ccache_dirs=(base / "var_run_ccache",),
            capsule_lfa_role_file=base / "capsule" / "lfa_role",
            gitcookies_path=base / "home" / ".gitcookies",
            oneplatform_sso_bin=base / "google_data" / "oneplatform" / "sso",
            google_data_dir=base / "google_data",
            adc_credentials_path=(base / "gcloud" /
                                  "application_default_credentials.json"),
            sso_cookie_dir=base / "sso_cookies",
            allow_env_credential_paths=allow_env_credential_paths,
            is_tty_probe=is_tty_probe,
        )


@dataclass(frozen=True)
class CredentialEvidence:
    """Non-secret principal summary gathered from active credential caches."""

    loas_principals: tuple[str, ...] = ()
    env_loas_principals: tuple[str, ...] = ()
    sso_principals: tuple[str, ...] = ()
    lfa_role_principal: str | None = None
    gitcookies_principals: tuple[str, ...] = ()
    active_sources: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for attr in ("loas_principals", "env_loas_principals", "sso_principals",
                     "gitcookies_principals", "active_sources"):
            vals = {str(v) for v in getattr(self, attr) if v}
            object.__setattr__(self, attr, tuple(sorted(vals)))

    @property
    def transport_principals(self) -> frozenset[str]:
        """Returns active LOAS2/SSO/GoB principals excluding static `lfa_role`."""
        items: set[str] = set()
        items.update(self.loas_principals)
        items.update(self.env_loas_principals)
        items.update(self.sso_principals)
        items.update(self.gitcookies_principals)
        return frozenset(items)

    @property
    def all_principals(self) -> frozenset[str]:
        """Returns the union of all discovered non-secret principal names."""
        if self.lfa_role_principal:
            return self.transport_principals | {self.lfa_role_principal}
        return self.transport_principals

    @property
    def role_principals(self) -> frozenset[str]:
        """Returns discovered principals matching `ROLE_AGENT_PREFIXES`."""
        return frozenset(
            p for p in self.all_principals if is_role_agent_principal(p))

    @property
    def eng_role_principals(self) -> frozenset[str]:
        """Returns discovered principals matching `ENG_ROLE_AGENT_PREFIXES`."""
        return frozenset(
            p for p in self.all_principals if is_engineering_agent_principal(p))

    @property
    def human_principals(self) -> frozenset[str]:
        """Returns discovered principals NOT matching `ROLE_AGENT_PREFIXES`."""
        return frozenset(
            p for p in self.all_principals if not is_role_agent_principal(p))

    @property
    def has_any_active_human_cred(self) -> bool:
        """Returns True if any non-role credential principal is active."""
        return bool(self.human_principals)

    def has_active_role_cred(self, principal: str) -> bool:
        """Returns True iff `principal` has an active transport credential."""
        norm = normalize_principal_name(principal)
        return (bool(norm) and is_role_agent_principal(norm) and
                norm in self.transport_principals)


def _is_non_empty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _is_named_principal(token: str) -> bool:
    """Rejects empty strings and purely numeric UID suffixes (`loas-2000`)."""
    return bool(token) and not token.isdigit()


def _is_dir_safe(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _strip_loas_prefix(name: str) -> str:
    if name.lower().startswith("loas-"):
        return name[len("loas-"):]
    return name


def _strip_loas_suffix(name: str) -> str:
    lower = name.lower()
    for suffix in _LOAS_SUFFIXES:
        if lower.endswith(suffix):
            return name[:len(name) - len(suffix)]
    return name


def _safe_iterdir(directory: Path) -> list[Path]:
    try:
        if not directory.is_dir():
            return []
        return sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError:
        return []


def _scan_loas_dir_for_files(container: Path, out: set[str]) -> bool:
    found = False
    for sub in (container / "cookies", container):
        for entry in _safe_iterdir(sub):
            if not _is_non_empty_file(entry):
                continue
            if entry.name.lower().endswith(".loas2credentials"):
                stem = _strip_loas_prefix(_strip_loas_suffix(entry.name))
                norm = normalize_principal_name(stem)
                if _is_named_principal(norm):
                    out.add(norm)
                    found = True
    return found


def _scan_loas_credentials_cache(cache_dir: Path, out: set[str]) -> None:
    for entry in _safe_iterdir(cache_dir):
        name = entry.name
        if name.startswith("loas-"):
            owner = normalize_principal_name(
                _strip_loas_suffix(name[len("loas-"):]))
            if _is_non_empty_file(entry):
                if _is_named_principal(owner):
                    out.add(owner)
            elif _is_dir_safe(entry):
                if (_scan_loas_dir_for_files(entry, out) and
                        _is_named_principal(owner)):
                    out.add(owner)
        elif name.startswith("sandbox-") and _is_dir_safe(entry):
            if _scan_loas_dir_for_files(entry, out):
                owner = normalize_principal_name(name[len("sandbox-"):])
                if is_role_agent_principal(owner):
                    out.add(owner)


def _scan_loas_flat_dir(directory: Path, out: set[str]) -> None:
    for entry in _safe_iterdir(directory):
        if not entry.name.startswith("loas-"):
            continue
        owner = normalize_principal_name(
            _strip_loas_suffix(entry.name[len("loas-"):]))
        if _is_non_empty_file(entry):
            if _is_named_principal(owner):
                out.add(owner)
        elif _is_dir_safe(entry):
            has_cred = _scan_loas_dir_for_files(entry, out) or any(
                _is_non_empty_file(child) for child in _safe_iterdir(entry))
            if has_cred and _is_named_principal(owner):
                out.add(owner)


def _extract_env_loas_principal(cred_path: Path) -> str | None:
    if not _is_non_empty_file(cred_path):
        return None
    name = cred_path.name
    if name.lower().endswith(".loas2credentials"):
        stem = _strip_loas_prefix(_strip_loas_suffix(name))
        norm = normalize_principal_name(stem)
        if _is_named_principal(norm):
            return norm
    if name.lower().startswith("loas-"):
        norm = normalize_principal_name(_strip_loas_suffix(name[len("loas-"):]))
        if _is_named_principal(norm):
            return norm
    for parent in (cred_path.parent, cred_path.parent.parent):
        if parent.name.startswith("loas-"):
            norm = normalize_principal_name(parent.name[len("loas-"):])
            if _is_named_principal(norm):
                return norm
        elif parent.name.startswith("sandbox-"):
            norm = normalize_principal_name(parent.name[len("sandbox-"):])
            if is_role_agent_principal(norm):
                return norm
    return None


def _scan_sso_ccache_dir(ccache_dir: Path, out: set[str]) -> None:
    for entry in _safe_iterdir(ccache_dir):
        if not entry.name.startswith("sso-") or not _is_dir_safe(entry):
            continue
        if _is_non_empty_file(entry / "ticket.bound"):
            norm = normalize_principal_name(entry.name[len("sso-"):])
            if _is_named_principal(norm):
                out.add(norm)


def _read_lfa_role_principal(path: Path | None) -> str | None:
    if path is None or not _is_non_empty_file(path):
        return None
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_LFA_ROLE_BYTES)
    except OSError:
        return None
    for line in raw.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" in stripped:
            key, val = stripped.split("=", 1)
            if key.strip().lower() in ("role", "lfa_role", "principal"):
                norm = normalize_principal_name(val)
                if _is_named_principal(norm):
                    return norm
            continue
        norm = normalize_principal_name(stripped)
        if _is_named_principal(norm):
            return norm
    return None


def _read_gitcookies_principals(path: Path | None) -> set[str]:
    found: set[str] = set()
    if path is None or not _is_non_empty_file(path):
        return found
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_GITCOOKIES_BYTES)
    except OSError:
        return found
    for raw_line in raw.decode("utf-8", errors="replace").splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.lstrip(" ").startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7 or not parts[0].strip():
            continue
        # Strictly inspect cookie LHS before '='; discard the secret RHS token.
        lhs, sep, rhs = parts[6].strip().partition("=")
        has_token = bool(rhs.strip())
        del rhs
        if not sep or not has_token:
            continue
        match = _GITCOOKIE_LHS_RE.fullmatch(lhs.strip())
        if match:
            norm = normalize_principal_name(match.group(1))
            if _is_named_principal(norm):
                found.add(norm)
    return found


def probe_credentials(
    roots: CredentialProbeRoots | None = None,
    env: Mapping[str, str] | None = None,
) -> CredentialEvidence:
    """Probes LOAS2, SSO, LFA role, and `~/.gitcookies` under `roots`."""
    active_env = os.environ if env is None else env
    active_roots = roots or CredentialProbeRoots.default(env=active_env)
    loas_found: set[str] = set()
    env_loas_found: set[str] = set()
    sso_found: set[str] = set()
    sources: set[str] = set()

    for cache_dir in active_roots.loas_credentials_cache_dirs:
        _scan_loas_credentials_cache(cache_dir, loas_found)
    for ccache_dir in active_roots.loas_ccache_dirs:
        _scan_loas_flat_dir(ccache_dir, loas_found)
    if active_roots.tmp_dir is not None:
        _scan_loas_flat_dir(active_roots.tmp_dir, loas_found)
    if loas_found:
        sources.add("loas2")

    if active_roots.allow_env_credential_paths:
        for var in (ENV_LOAS2_CORP_CREDENTIALS, ENV_LOAS2_PROD_CREDENTIALS):
            raw_path = str(active_env.get(var) or "").strip()
            if not raw_path:
                continue
            extracted = _extract_env_loas_principal(Path(raw_path))
            if extracted:
                env_loas_found.add(extracted)
                sources.add("env_loas2")

    for sso_dir in active_roots.sso_ccache_dirs:
        _scan_sso_ccache_dir(sso_dir, sso_found)
    if sso_found:
        sources.add("sso")

    lfa_role = _read_lfa_role_principal(active_roots.capsule_lfa_role_file)
    if lfa_role:
        sources.add("lfa_role")

    gitcookies = _read_gitcookies_principals(active_roots.gitcookies_path)
    if gitcookies:
        sources.add("gitcookies")

    return CredentialEvidence(
        loas_principals=tuple(sorted(loas_found)),
        env_loas_principals=tuple(sorted(env_loas_found)),
        sso_principals=tuple(sorted(sso_found)),
        lfa_role_principal=lfa_role,
        gitcookies_principals=tuple(sorted(gitcookies)),
        active_sources=tuple(sorted(sources)),
    )
