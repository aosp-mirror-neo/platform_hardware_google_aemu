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
"""Target user identity, bounded supplementary groups, and env sanitization."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
from typing import Any, Protocol

from core.errors import EmuCliError
from install.user_home_creds import (
    CredentialSwitcher,
    DARWIN_NGROUPS_MAX,
    DEFAULT_CREDENTIAL_STATE,
    DroppedEuidState,
    PosixCredentialSwitcher,
    clamp_supplementary_groups,
    make_dropped_euid_state,
)

_DARWIN_NGROUPS_MAX: int = DARWIN_NGROUPS_MAX
_DECIMAL_UID_RE = re.compile(r"^[0-9]+$")
_XDG_HOME_DEFAULTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("XDG_CONFIG_HOME", (".config",)),
    ("XDG_CACHE_HOME", (".cache",)),
    ("XDG_DATA_HOME", (".local", "share")),
    ("XDG_STATE_HOME", (".local", "state")),
)

__all__: tuple[str, ...] = (
    "CredentialSwitcher",
    "DEFAULT_CREDENTIAL_STATE",
    "DroppedEuidState",
    "PasswdEntry",
    "PosixCredentialSwitcher",
    "TargetUserIdentity",
    "build_sanitized_child_env",
    "make_dropped_euid_state",
    "resolve_bounded_supplementary_groups",
    "resolve_target_user_identity",
)


class PasswdEntry(Protocol):
    """Minimal subset of `pwd.struct_passwd` required for resolution."""

    @property
    def pw_name(self) -> str:
        """Account username."""

    @property
    def pw_uid(self) -> int:
        """Numeric user ID."""

    @property
    def pw_gid(self) -> int:
        """Numeric primary group ID."""

    @property
    def pw_dir(self) -> str:
        """Home directory path string."""


def _lookup_passwd_entry(uid: int) -> PasswdEntry:
    """Fetches a `pwd` database entry for `uid` on POSIX platforms."""
    import pwd  # pylint: disable=import-outside-toplevel

    return pwd.getpwuid(uid)


def _default_getgrouplist(username: str, primary_gid: int) -> list[int]:
    """Returns supplementary group IDs via `os.getgrouplist` if supported."""
    getter = getattr(os, "getgrouplist", None)
    return list(getter(username, primary_gid)) if getter else [primary_gid]


def resolve_bounded_supplementary_groups(
    username: str,
    primary_gid: int,
    *,
    getgrouplist_fn: Callable[[str, int], list[int]] | None = None,
    sysconf_fn: Callable[[str], int] | None = None,
    platform_name: str | None = None,
) -> tuple[int, ...]:
    """Resolves supplementary groups clamped to `SC_NGROUPS_MAX`.

    Prioritizes `primary_gid` first and deduplicates preserving order. On
    macOS Darwin, clamps strictly to at most 16 groups (`XNU NGROUPS_MAX`).
    """
    plat = sys.platform if platform_name is None else platform_name
    if plat == "win32":
        return ()

    lookup = _default_getgrouplist if getgrouplist_fn is None else getgrouplist_fn
    try:
        raw_groups = list(lookup(username, primary_gid))
    except (OSError, KeyError, ValueError):
        raw_groups = []

    return clamp_supplementary_groups(
        raw_groups,
        primary_gid,
        sysconf_fn=sysconf_fn,
        platform_name=plat,
    )


def _is_path_inside_root(candidate: str, root: Path) -> bool:
    """Checks lexically whether `candidate` resides inside `root`."""
    if not candidate:
        return False
    cand = Path(candidate)
    if not cand.is_absolute():
        return False
    norm_c = Path(os.path.normpath(str(cand)))
    norm_r = Path(os.path.normpath(str(root)))
    try:
        norm_c.relative_to(norm_r)
        return True
    except ValueError:
        return False


def build_sanitized_child_env(
    identity: TargetUserIdentity,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Builds a child environment targeting `identity` with `SUDO_*` stripped."""
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if not k.startswith("SUDO_")}
    env["HOME"] = str(identity.home_dir)
    env["USER"] = identity.username
    env["LOGNAME"] = identity.username

    for var_name, rel_parts in _XDG_HOME_DEFAULTS:
        existing = env.get(var_name, "")
        if not existing or not _is_path_inside_root(existing,
                                                    identity.home_dir):
            env[var_name] = str(identity.home_dir.joinpath(*rel_parts))

    runtime_dir = env.get("XDG_RUNTIME_DIR")
    if runtime_dir is not None and identity.uid != 0:
        norm_rt = os.path.normpath(runtime_dir)
        expected_rt = f"/run/user/{identity.uid}"
        if norm_rt == "/run/user/0" or (norm_rt.startswith("/run/user/") and
                                        norm_rt != expected_rt):
            env.pop("XDG_RUNTIME_DIR", None)
    return env


@dataclass(frozen=True)
class TargetUserIdentity:
    """Resolved non-privileged (or genuine root) target user identity."""

    uid: int
    gid: int
    username: str
    home_dir: Path
    is_sudo_escalated: bool = False
    platform_name: str = ""

    def build_sanitized_env(
        self,
        base_env: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Returns a copy of `base_env` stripped of `SUDO_*` for this user."""
        return build_sanitized_child_env(self, base_env=base_env)

    def build_subprocess_kwargs(
        self,
        base_env: Mapping[str, str] | None = None,
        *,
        getgrouplist_fn: Callable[[str, int], list[int]] | None = None,
        sysconf_fn: Callable[[str], int] | None = None,
    ) -> dict[str, Any]:
        """Returns drop-privilege `subprocess` kwargs when escalated via sudo."""
        plat = self.platform_name or sys.platform
        if plat == "win32" or not self.is_sudo_escalated:
            return {}
        groups = resolve_bounded_supplementary_groups(
            self.username,
            self.gid,
            getgrouplist_fn=getgrouplist_fn,
            sysconf_fn=sysconf_fn,
            platform_name=plat,
        )
        return {
            "user": self.uid,
            "group": self.gid,
            "extra_groups": list(groups),
            "env": build_sanitized_child_env(self, base_env=base_env),
        }


def resolve_target_user_identity(
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    geteuid_fn: Callable[[], int] | None = None,
    getegid_fn: Callable[[], int] | None = None,
    getpwuid_fn: Callable[[int], PasswdEntry] | None = None,
    home_fallback_fn: Callable[[], Path] | None = None,
) -> TargetUserIdentity:
    """Resolves the target user identity before any `~` expansion or I/O."""
    plat = sys.platform if platform_name is None else platform_name
    environ = os.environ if env is None else env
    fb_home = ((lambda: Path(os.path.expanduser("~")))
               if home_fallback_fn is None else home_fallback_fn)

    if plat == "win32":
        uname = environ.get("USERNAME") or environ.get("USER") or "user"
        return TargetUserIdentity(0, 0, uname, Path(fb_home()), False, plat)

    euid = os.geteuid() if geteuid_fn is None else int(geteuid_fn())
    egid = os.getegid() if getegid_fn is None else int(getegid_fn())
    pw_lookup = _lookup_passwd_entry if getpwuid_fn is None else getpwuid_fn

    if euid == 0 and "SUDO_UID" in environ:
        raw_uid = environ["SUDO_UID"]
        if not isinstance(raw_uid,
                          str) or not _DECIMAL_UID_RE.fullmatch(raw_uid):
            raise EmuCliError(
                f"Malformed SUDO_UID environment variable: {raw_uid!r}.",
                remediation="Re-run without sudo or set a valid SUDO_UID.",
                error_code="INVALID_SUDO_UID",
            )
        sudo_uid = int(raw_uid)
        if sudo_uid > 0:
            try:
                pw = pw_lookup(sudo_uid)
            except (KeyError, OSError, ValueError) as exc:
                raise EmuCliError(
                    f"Could not resolve passwd entry for SUDO_UID={sudo_uid}: {exc}",
                    remediation=
                    "Re-run emu-dev-cli as the target unprivileged user without sudo.",
                    error_code="UNRESOLVABLE_SUDO_UID",
                    cause=exc,
                ) from exc
            if not pw.pw_dir or not os.path.isabs(pw.pw_dir):
                raise EmuCliError(
                    f"Invalid home dir {pw.pw_dir!r} for SUDO_UID={sudo_uid}.",
                    remediation="Ensure passwd specifies an absolute home dir.",
                    error_code="INVALID_SUDO_HOME_DIR",
                )
            if not pw.pw_name:
                raise EmuCliError(
                    f"Empty username in passwd entry for SUDO_UID={sudo_uid}.",
                    remediation="Ensure passwd record has a valid username.",
                    error_code="UNRESOLVABLE_SUDO_UID",
                )
            return TargetUserIdentity(
                uid=sudo_uid,
                gid=int(pw.pw_gid),
                username=str(pw.pw_name),
                home_dir=Path(pw.pw_dir),
                is_sudo_escalated=True,
                platform_name=plat,
            )

    if euid == 0:
        sudo_user = environ.get("SUDO_USER", "").strip()
        if sudo_user and sudo_user != "root" and "SUDO_UID" not in environ:
            raise EmuCliError(
                f"SUDO_USER={sudo_user!r} is set without SUDO_UID as root.",
                remediation="Run without sudo or preserve SUDO_UID.",
                error_code="MISSING_SUDO_UID",
            )

    username = environ.get("USER") or environ.get("LOGNAME") or ""
    home_dir: Path | None = None
    try:
        pw = pw_lookup(euid)
        if not username and pw.pw_name:
            username = str(pw.pw_name)
        if euid == 0 and "HOME" not in environ and pw.pw_dir:
            home_dir = Path(pw.pw_dir)
    except (KeyError, OSError):
        pass

    if not username:
        username = "root" if euid == 0 else str(euid)
    if home_dir is None:
        resolved = Path(fb_home())
        home_dir = Path(
            "/root") if euid == 0 and str(resolved) == "~" else resolved

    return TargetUserIdentity(euid, egid, username, home_dir, False, plat)
