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
"""POSIX kernel UID partition and principal normalization (`:emu_core`).

Internal helper module; callers should import via `core.actor_policy`.
Never reads mutable `USER`, `LOGNAME`, or `USERNAME` environment variables.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
import os
import re
from typing import Final

ROLE_AGENT_PREFIXES: Final[tuple[str, ...]] = ("groupagent-", "corpagent-")
ENG_ROLE_AGENT_PREFIXES: Final[tuple[str, ...]] = (
    "groupagent-",
    "corpagent-eng-",
)

MIN_HUMAN_UID: Final[int] = 500
NON_HUMAN_ACCOUNT_NAMES: Final[frozenset[str]] = frozenset({
    "nfsnobody",
    "nobody",
    "root",
})

_PRINCIPAL_RE: Final[re.Pattern[str]] = re.compile(
    r"\A[a-z0-9][a-z0-9._-]{0,127}\Z")
_UID_ERRORS: Final[tuple[type[BaseException], ...]] = (
    ImportError,
    AttributeError,
    KeyError,
    OSError,
    OverflowError,
    ValueError,
)

UidProvider = Callable[[], tuple[int | None, str | None]]
UidLookup = Callable[[int], str | None]


class HostUidClassification(str, Enum):
    """3-way partition of the host POSIX kernel UID identity."""

    VERIFIED_UNPRIVILEGED_HUMAN = "verified_unprivileged_human"
    VERIFIED_ROLE_AGENT = "verified_role_agent"
    PRIVILEGED_OR_AMBIGUOUS = "privileged_or_ambiguous"


def _has_control_or_sep(text: str) -> bool:
    return any(
        ord(ch) < 0x20 or ord(ch) == 0x7F or ch in ("/", "\t") for ch in text)


def normalize_principal_name(raw: str | None) -> str:
    """Extracts a canonical lowercase username from a principal or email."""
    if not raw:
        return ""
    text = str(raw).strip()
    if not text or _has_control_or_sep(text):
        return ""
    if "\\" in text:
        text = text.rsplit("\\", 1)[-1].strip()
    if "@" in text:
        text = text.split("@", 1)[0].strip()
    lowered = text.lower()
    if not _PRINCIPAL_RE.fullmatch(lowered):
        return ""
    return lowered


def is_role_agent_principal(principal: str | None) -> bool:
    """Returns True if `principal` starts with a known role-agent prefix."""
    name = normalize_principal_name(principal)
    return bool(name) and name.startswith(ROLE_AGENT_PREFIXES)


def is_engineering_agent_principal(principal: str | None) -> bool:
    """Returns True if `principal` matches `ENG_ROLE_AGENT_PREFIXES`."""
    name = normalize_principal_name(principal)
    return bool(name) and name.startswith(ENG_ROLE_AGENT_PREFIXES)


def default_lookup_uid_name(uid: int) -> str | None:
    """Looks up the POSIX `pw_name` for `uid`, failing closed on errors."""
    if uid < 0:
        return None
    try:
        import pwd  # POSIX-only stdlib module.

        name = getattr(pwd.getpwuid(uid), "pw_name", None)
        return str(name) if name else None
    except _UID_ERRORS:
        return None


def default_uid_provider() -> tuple[int | None, str | None]:
    """Reads kernel `(uid, pw_name)` safely across POSIX and Windows."""
    try:
        if not hasattr(os, "getuid"):
            return (None, None)
        uid = int(os.getuid())
    except (AttributeError, OSError, ValueError):
        return (None, None)
    return (uid, default_lookup_uid_name(uid))


def _normalize_kernel_username(raw_name: object) -> str | None:
    if raw_name is None:
        return None
    cleaned = str(raw_name).strip()
    if (not cleaned or _has_control_or_sep(cleaned) or "@" in cleaned or
            "\\" in cleaned):
        return None
    cand = cleaned.lower()
    if _PRINCIPAL_RE.fullmatch(cand):
        return cand
    return None


@dataclass(frozen=True)
class PrincipalResolution:
    """Immutable result of classifying the host process kernel identity."""

    uid: int | None
    kernel_username: str | None
    classification: HostUidClassification
    sudo_uid: str | None = None
    sudo_username: str | None = None
    sudo_uid_malformed: bool = False
    reason: str = ""

    @property
    def principal_name(self) -> str | None:
        """Returns verified principal name, or `None` when ambiguous."""
        if self.classification == HostUidClassification.PRIVILEGED_OR_AMBIGUOUS:
            return None
        return self.kernel_username

    @property
    def email(self) -> str | None:
        """Returns `<principal_name>@google.com`, or `None` when ambiguous."""
        name = self.principal_name
        return f"{name}@google.com" if name else None

    @property
    def is_role_agent(self) -> bool:
        """Returns True only for verified non-sudo role-agent principals."""
        return (self.classification == HostUidClassification.VERIFIED_ROLE_AGENT
                and is_role_agent_principal(self.kernel_username))

    @property
    def is_engineering_agent(self) -> bool:
        """Returns True only for verified `groupagent-*`/`corpagent-eng-*`."""
        return (self.classification == HostUidClassification.VERIFIED_ROLE_AGENT
                and is_engineering_agent_principal(self.kernel_username))

    @property
    def is_verified_human(self) -> bool:
        """Returns True strictly for `VERIFIED_UNPRIVILEGED_HUMAN`."""
        return (self.classification ==
                HostUidClassification.VERIFIED_UNPRIVILEGED_HUMAN)


def resolve_host_principal(
    env: Mapping[str, str] | None = None,
    *,
    uid_provider: UidProvider | None = None,
    uid_lookup: UidLookup | None = None,
) -> PrincipalResolution:
    """Resolves kernel UID into the 3-way `HostUidClassification` partition."""
    active_env = os.environ if env is None else env
    read_uid = uid_provider or default_uid_provider
    lookup_uid = uid_lookup or default_lookup_uid_name

    try:
        raw_uid, raw_name = read_uid()
    except _UID_ERRORS:
        raw_uid, raw_name = (None, None)

    uid: int | None = (raw_uid if isinstance(raw_uid, int) and
                       not isinstance(raw_uid, bool) else None)
    norm_name = _normalize_kernel_username(raw_name)

    raw_sudo = str(active_env.get("SUDO_UID") or "").strip()
    if raw_sudo:
        sudo_user: str | None = None
        malformed = False
        if raw_sudo.isascii() and raw_sudo.isdigit():
            try:
                norm_sudo = normalize_principal_name(lookup_uid(int(raw_sudo)))
                sudo_user = norm_sudo or None
            except _UID_ERRORS:
                sudo_user = None
        else:
            malformed = True
        return PrincipalResolution(
            uid=uid,
            kernel_username=norm_name,
            classification=HostUidClassification.PRIVILEGED_OR_AMBIGUOUS,
            sudo_uid=raw_sudo,
            sudo_username=sudo_user,
            sudo_uid_malformed=malformed,
            reason=f"SUDO_UID={raw_sudo!r} is set; identity is ambiguous.",
        )

    if uid is None or norm_name is None:
        return PrincipalResolution(
            uid=uid,
            kernel_username=norm_name,
            classification=HostUidClassification.PRIVILEGED_OR_AMBIGUOUS,
            reason="Kernel UID or username is unavailable or unmapped.",
        )
    if uid <= 0 or norm_name == "root":
        return PrincipalResolution(
            uid=uid,
            kernel_username=norm_name,
            classification=HostUidClassification.PRIVILEGED_OR_AMBIGUOUS,
            reason=f"Privileged or invalid UID {uid} ({norm_name!r}).",
        )
    if is_role_agent_principal(norm_name):
        return PrincipalResolution(
            uid=uid,
            kernel_username=norm_name,
            classification=HostUidClassification.VERIFIED_ROLE_AGENT,
            reason=f"Verified role-agent account {norm_name!r} (uid={uid}).",
        )
    if uid < MIN_HUMAN_UID or norm_name in NON_HUMAN_ACCOUNT_NAMES:
        return PrincipalResolution(
            uid=uid,
            kernel_username=norm_name,
            classification=HostUidClassification.PRIVILEGED_OR_AMBIGUOUS,
            reason=f"System pseudo-account {norm_name!r} (uid={uid}).",
        )
    return PrincipalResolution(
        uid=uid,
        kernel_username=norm_name,
        classification=HostUidClassification.VERIFIED_UNPRIVILEGED_HUMAN,
        reason=f"Verified unprivileged human UID {uid} ({norm_name!r}).",
    )
