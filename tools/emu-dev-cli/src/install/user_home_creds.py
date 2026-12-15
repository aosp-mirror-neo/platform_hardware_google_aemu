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
"""Re-entrant POSIX effective credential and supplementary-group switching."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import contextlib
import errno
import os
import sys
import threading
from typing import Protocol, runtime_checkable

from core.errors import EmuCliError

DARWIN_NGROUPS_MAX: int = 16


def _default_sysconf(name: str) -> int:
    """Queries `os.sysconf(name)`, returning `-1` when unavailable."""
    sysconf = getattr(os, "sysconf", None)
    return int(sysconf(name)) if sysconf else -1


def clamp_supplementary_groups(
    groups: Sequence[int],
    primary_gid: int,
    *,
    sysconf_fn: Callable[[str], int] | None = None,
    platform_name: str | None = None,
) -> tuple[int, ...]:
    """Deduplicates `groups` with `primary_gid` first and bounds to kernel max.

    Prioritizes `primary_gid` first, skips negative entries, and preserves
    insertion order. On macOS Darwin, clamps strictly to at most 16 entries
    (`XNU NGROUPS_MAX`).
    """
    ordered: list[int] = [int(primary_gid)]
    seen: set[int] = {int(primary_gid)}
    for gid in groups:
        gid_int = int(gid)
        if gid_int >= 0 and gid_int not in seen:
            seen.add(gid_int)
            ordered.append(gid_int)

    plat = sys.platform if platform_name is None else platform_name
    query_sc = _default_sysconf if sysconf_fn is None else sysconf_fn
    try:
        sc_max = int(query_sc("SC_NGROUPS_MAX"))
    except (OSError, ValueError):
        sc_max = -1

    limit: int | None = None
    if plat == "darwin":
        limit = (min(sc_max, DARWIN_NGROUPS_MAX)
                 if sc_max > 0 else DARWIN_NGROUPS_MAX)
    elif sc_max > 0:
        limit = sc_max

    if limit is not None and len(ordered) > limit:
        return tuple(ordered[:limit])
    return tuple(ordered)


@runtime_checkable
class CredentialSwitcher(Protocol):
    """POSIX effective credential and supplementary-group transition interface."""

    def geteuid(self) -> int:
        """Returns the current effective user ID."""

    def getegid(self) -> int:
        """Returns the current effective group ID."""

    def getgroups(self) -> list[int]:
        """Returns the current supplementary group IDs."""

    def setgroups(self, groups: Sequence[int]) -> None:
        """Sets the supplementary group IDs of the process."""

    def seteuid(self, uid: int) -> None:
        """Sets the effective user ID of the process."""

    def setegid(self, gid: int) -> None:
        """Sets the effective group ID of the process."""


class PosixCredentialSwitcher:
    """Default `CredentialSwitcher` backed by `os.{get,set}{euid,egid,groups}`."""

    def geteuid(self) -> int:
        """Returns the current process effective user ID."""
        return os.geteuid()

    def getegid(self) -> int:
        """Returns the current process effective group ID."""
        return os.getegid()

    def getgroups(self) -> list[int]:
        """Returns the current process supplementary group IDs."""
        return list(os.getgroups())

    def setgroups(self, groups: Sequence[int]) -> None:
        """Sets the process supplementary group IDs via `os.setgroups`."""
        os.setgroups(groups)

    def seteuid(self, uid: int) -> None:
        """Sets the current process effective user ID."""
        os.seteuid(uid)

    def setegid(self, gid: int) -> None:
        """Sets the current process effective group ID."""
        os.setegid(gid)


def _is_too_many_groups_error(exc: BaseException) -> bool:
    """Returns `True` when `setgroups` rejected a group vector as oversized."""
    if isinstance(exc, ValueError):
        return True
    return isinstance(exc, OSError) and exc.errno == errno.EINVAL


def _restore_groups(
    switcher: CredentialSwitcher,
    orig_groups: list[int],
    orig_egid: int,
    context: str,
    *,
    best_effort: bool = False,
    sysconf_fn: Callable[[str], int] | None = None,
    platform_name: str | None = None,
) -> None:
    """Restores `orig_groups` while still root, handling macOS 16-group cap.

    On macOS (`darwin`), `os.getgroups()` can return more than 16 groups while
    `os.setgroups()` rejects >16 (`EINVAL`/`ValueError`). Pre-clamps oversized
    vectors with `clamp_supplementary_groups` (preserving `orig_egid` first),
    and falls back to the 16-entry prefix if `setgroups()` rejects an oversized
    vector with `EINVAL`/`ValueError`. Re-raises `CREDENTIAL_RESTORE_FAILED` on
    all other errors unless `best_effort=True`.
    """
    plat = sys.platform if platform_name is None else platform_name
    restore_vec = list(orig_groups)
    if plat == "darwin" and len(restore_vec) > DARWIN_NGROUPS_MAX:
        restore_vec = list(
            clamp_supplementary_groups(
                restore_vec,
                orig_egid,
                sysconf_fn=sysconf_fn,
                platform_name=plat,
            ))
    try:
        try:
            switcher.setgroups(list(restore_vec))
        except (OSError, ValueError) as exc:
            if not (len(restore_vec) > DARWIN_NGROUPS_MAX and
                    _is_too_many_groups_error(exc)):
                raise
            bounded = list(
                clamp_supplementary_groups(
                    restore_vec,
                    orig_egid,
                    sysconf_fn=sysconf_fn,
                    platform_name="darwin",
                ))
            switcher.setgroups(bounded)
    except BaseException as exc:
        if best_effort:
            return
        raise EmuCliError(
            f"Failed to restore supplementary groups to {restore_vec!r} "
            f"({context}): {exc}",
            error_code="CREDENTIAL_RESTORE_FAILED",
            cause=exc,
        ) from exc


class DroppedEuidState:
    """Re-entrant `RLock`-guarded effective credential transition manager."""

    def __init__(self) -> None:
        self.lock: threading.RLock = threading.RLock()
        self._depth: int = 0
        self._active_target: tuple[int, int] | None = None
        self._active_groups: tuple[int, ...] | None = None

    @contextlib.contextmanager
    def drop_to(
        self,
        target_uid: int,
        target_gid: int,
        *,
        switcher: CredentialSwitcher,
        target_groups: Sequence[int] | None = None,
        active_count_fn: Callable[[], int] = threading.active_count,
        platform_name: str | None = None,
        sysconf_fn: Callable[[str], int] | None = None,
    ) -> Iterator[bool]:
        """Drops supplementary groups, `egid`, and `euid`, then restores.

        Snapshots the current supplementary group vector with `getgroups()`,
        switches it while still root (`euid == 0`) via `setgroups()` BEFORE
        `setegid(target_gid)` and `seteuid(target_uid)`, so the process never
        retains root's supplementary groups (e.g. `[0]`) during dropped reads.
        Defaults `target_groups` to `(target_gid,)` when omitted.

        Asserts `active_count_fn() == 1` prior to dropping credentials on the
        outermost entry. Restores strictly as `seteuid(orig_euid)` ->
        `setegid(orig_egid)` -> `setgroups(orig_groups)` in `finally`. Raises
        `EmuCliError` with code `CREDENTIAL_RESTORE_FAILED` on any rollback or
        restore failure.
        """
        desired_groups = ((int(target_gid),) if target_groups is None else
                          tuple(int(g) for g in target_groups))
        with self.lock:
            if self._depth > 0:
                if (self._active_target != (target_uid, target_gid) or
                        self._active_groups != desired_groups):
                    raise EmuCliError(
                        f"Credential conflict: already dropped to "
                        f"{self._active_target} with groups "
                        f"{self._active_groups}.",
                        error_code="CREDENTIAL_SWITCH_CONFLICT",
                    )
                self._depth += 1
                try:
                    yield True
                finally:
                    self._depth -= 1
                return

            orig_euid = switcher.geteuid()
            if orig_euid != 0 or target_uid == 0:
                yield False
                return

            thread_count = int(active_count_fn())
            if thread_count != 1:
                raise EmuCliError(
                    f"Refusing to drop process-wide effective credentials with "
                    f"{thread_count} active threads (expected 1).",
                    remediation=
                    "Re-run emu-dev-cli without sudo in a single-threaded process.",
                    error_code="MULTITHREADED_CREDENTIAL_DROP",
                )

            orig_groups = list(switcher.getgroups())
            orig_egid = switcher.getegid()
            switcher.setgroups(list(desired_groups))
            try:
                switcher.setegid(target_gid)
            except BaseException:
                _restore_groups(
                    switcher,
                    orig_groups,
                    orig_egid,
                    "after setegid error",
                    sysconf_fn=sysconf_fn,
                    platform_name=platform_name,
                )
                raise
            try:
                switcher.seteuid(target_uid)
            except BaseException:
                try:
                    switcher.setegid(orig_egid)
                except BaseException as restore_exc:
                    _restore_groups(
                        switcher,
                        orig_groups,
                        orig_egid,
                        "after seteuid/setegid error",
                        best_effort=True,
                        sysconf_fn=sysconf_fn,
                        platform_name=platform_name,
                    )
                    raise EmuCliError(
                        f"Failed to restore egid after seteuid error: "
                        f"{restore_exc}",
                        error_code="CREDENTIAL_RESTORE_FAILED",
                        cause=restore_exc,
                    ) from restore_exc
                _restore_groups(
                    switcher,
                    orig_groups,
                    orig_egid,
                    "after seteuid error",
                    sysconf_fn=sysconf_fn,
                    platform_name=platform_name,
                )
                raise

            self._depth = 1
            self._active_target = (target_uid, target_gid)
            self._active_groups = desired_groups
            try:
                yield True
            finally:
                self._depth = 0
                self._active_target = None
                self._active_groups = None
                try:
                    switcher.seteuid(orig_euid)
                except BaseException as exc:
                    raise EmuCliError(
                        f"Failed to restore effective UID to {orig_euid}: {exc}",
                        error_code="CREDENTIAL_RESTORE_FAILED",
                        cause=exc,
                    ) from exc
                try:
                    switcher.setegid(orig_egid)
                except BaseException as exc:
                    _restore_groups(
                        switcher,
                        orig_groups,
                        orig_egid,
                        "on exit after setegid error",
                        best_effort=True,
                        sysconf_fn=sysconf_fn,
                        platform_name=platform_name,
                    )
                    raise EmuCliError(
                        f"Failed to restore effective GID to {orig_egid}: {exc}",
                        error_code="CREDENTIAL_RESTORE_FAILED",
                        cause=exc,
                    ) from exc
                _restore_groups(
                    switcher,
                    orig_groups,
                    orig_egid,
                    "on exit",
                    sysconf_fn=sysconf_fn,
                    platform_name=platform_name,
                )


DEFAULT_CREDENTIAL_STATE: DroppedEuidState = DroppedEuidState()


def make_dropped_euid_state() -> DroppedEuidState:
    """Creates an isolated `DroppedEuidState` guarded by its own `RLock`."""
    return DroppedEuidState()
