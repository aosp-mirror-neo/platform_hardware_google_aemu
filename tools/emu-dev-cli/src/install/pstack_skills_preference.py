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
"""Persisted `--pstack-skills` preference codec and argparse helper."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, NamedTuple

ENV_HARNESS_INSTALL_STATE_FILE: str = "EMU_DEV_CLI_HARNESS_INSTALL_STATE_FILE"
HARNESS_INSTALL_STATE_FILENAME: str = "harness_install_state.json"
STATE_FORMAT_VERSION: int = 1
PSTACK_SKILLS_CHOICES: tuple[str, ...] = ("auto", "bundle", "omit")


class PreferenceProblem(NamedTuple):
    """Named diagnostic recorded when reading preference state fails."""

    code: str
    path: str
    detail: str


class PreferenceReadResult(NamedTuple):
    """Result of reading stored `--pstack-skills` preference for a destination.

    Attributes:
        mode: Stored choice (`'auto'`, `'bundle'`, or `'omit'`), `None` when
            no state file or destination entry exists, or `'auto'` alongside
            non-empty `problems` when the file is unreadable, invalid, or
            refused under sudo.
        problems: Ordered non-fatal `PreferenceProblem` records detected during
            read/parse/validation; empty on a clean hit or missing entry.
    """

    mode: str | None
    problems: tuple[PreferenceProblem, ...] = ()


def add_pstack_skills_argument(parser: argparse.ArgumentParser) -> None:
    """Registers the reusable `--pstack-skills` flag (`default=None`)."""
    parser.add_argument(
        "--pstack-skills",
        dest="pstack_skills",
        choices=PSTACK_SKILLS_CHOICES,
        default=None,
        help=("Vendored pstack skill policy: 'auto', 'bundle', or 'omit'. "
              "Omitting preserves any prior explicit choice."),
    )


def resolve_harness_install_state_path(
    *,
    home_dir: Path | str | None = None,
    state_file: Path | str | None = None,
) -> Path:
    """Resolves `harness_install_state.json` path honoring test/env overrides."""
    if state_file is not None:
        return Path(os.path.abspath(os.path.expanduser(os.fspath(state_file))))
    env_override = os.environ.get(ENV_HARNESS_INSTALL_STATE_FILE, "").strip()
    if env_override:
        return Path(os.path.abspath(os.path.expanduser(env_override)))
    raw_home = os.fspath(home_dir) if home_dir is not None else os.fspath(Path.home())
    base_home = Path(os.path.abspath(os.path.expanduser(raw_home)))
    return base_home / ".android" / "emu-dev-cli" / HARNESS_INSTALL_STATE_FILENAME


def canonical_dest_dir_key(dest_dir: Path | str) -> str:
    """Returns canonical destination directory key isolating per-install state."""
    raw = Path(os.path.expanduser(os.fspath(dest_dir)))
    try:
        return str(raw.resolve(strict=False))
    except OSError:
        return os.path.abspath(os.fspath(raw))


def _is_sudo_escalated(fs: Any = None) -> bool:
    ident = getattr(fs, "identity", None)
    if ident is not None:
        if getattr(ident, "is_sudo_escalated", False):
            return True
        switcher = getattr(fs, "switcher", None)
        euid = (switcher.geteuid() if switcher is not None
                else (os.geteuid() if hasattr(os, "geteuid") else None))
        return euid == 0 and getattr(ident, "uid", None) != 0
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        sudo_uid = os.environ.get("SUDO_UID", "").strip()
        if sudo_uid and sudo_uid != "0":
            return True
        sudo_user = os.environ.get("SUDO_USER", "").strip()
        return bool(sudo_user and sudo_user != "root")
    return False


def _path_is_under_home(state_path: Path, home_dir: Path | str) -> bool:
    from install.user_home_posix_ops import split_relative_parts_lexical

    home_p = Path(os.path.abspath(os.path.expanduser(os.fspath(home_dir))))
    try:
        return split_relative_parts_lexical(
            home_p,
            state_path,
            resolved_home=None,
            case_insensitive=(os.name == "nt"),
        ) is not None
    except Exception:
        return False


def _classify_stat_kind(st: Any) -> str:
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    file_attrs = getattr(st, "st_file_attributes", 0) or 0
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if (file_attrs & reparse_flag) or getattr(st, "st_reparse_tag", 0):
        return "reparse_point"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return "other"


def _select_read_fs(
    state_path: Path,
    fs: Any,
    *,
    home_dir: Path | str | None = None,
) -> tuple[Any, PreferenceProblem | None]:
    """Selects `fs` or local fallback, refusing outside-home root reads."""
    abs_path = Path(os.path.abspath(state_path))
    if fs is not None and hasattr(fs, "contains_path"):
        if fs.contains_path(abs_path):
            return fs, None
        if _is_sudo_escalated(fs):
            return None, PreferenceProblem(
                "preference_read_failed",
                str(state_path),
                f"Refused preference read outside verified home directory {str(fs.home_dir)!r} under sudo.",
            )
        return None, None
    if _is_sudo_escalated(fs):
        check_home = home_dir
        if check_home is None:
            from core.errors import EmuCliError
            from install.user_home_identity import resolve_target_user_identity
            try:
                check_home = resolve_target_user_identity().home_dir
            except (EmuCliError, KeyError, OSError, ValueError) as exc:
                return None, PreferenceProblem(
                    "preference_read_failed",
                    str(state_path),
                    f"Unable to resolve target home directory under sudo: {exc}",
                )
        if not _path_is_under_home(abs_path, check_home):
            return None, PreferenceProblem(
                "preference_read_failed",
                str(state_path),
                f"Refused preference read outside verified home directory {str(check_home)!r} under sudo.",
            )
    return fs, None


def _read_state_bytes(
    state_path: Path,
    fs: Any,
    *,
    home_dir: Path | str | None = None,
) -> tuple[bytes | None, PreferenceProblem | None]:
    use_fs, guard_prob = _select_read_fs(state_path, fs, home_dir=home_dir)
    if guard_prob is not None:
        return None, guard_prob
    lstat_fn = use_fs.lstat if use_fs is not None else os.lstat
    read_fn = use_fs.read_bytes if use_fs is not None else Path.read_bytes
    try:
        st = lstat_fn(state_path)
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    except Exception as exc:
        return None, PreferenceProblem("preference_read_failed", str(state_path), str(exc))
    kind = _classify_stat_kind(st)
    if kind != "file":
        return None, PreferenceProblem(
            "invalid_preference_file_type", str(state_path),
            f"Expected regular file for harness install state, found {kind}",
        )
    try:
        return read_fn(state_path), None
    except FileNotFoundError:
        return None, None
    except Exception as exc:
        return None, PreferenceProblem("preference_read_failed", str(state_path), str(exc))


def _parse_state_doc(
    raw: bytes, state_path: Path
) -> tuple[dict[str, Any] | None, PreferenceProblem | None]:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        return None, PreferenceProblem("invalid_preference_utf8", str(state_path), str(exc))
    except (ValueError, TypeError, RecursionError) as exc:
        return None, PreferenceProblem("invalid_preference_json", str(state_path), str(exc))
    if not isinstance(doc, dict):
        return None, PreferenceProblem("invalid_preference_shape", str(state_path),
                                       f"Expected JSON object, got {type(doc).__name__}")
    ver = doc.get("version")
    if type(ver) is not int or ver != STATE_FORMAT_VERSION:  # pylint: disable=unidiomatic-typecheck
        return None, PreferenceProblem(
            "unknown_preference_version",
            str(state_path),
            f"Unsupported preference format version: got {ver!r}, expected {STATE_FORMAT_VERSION}",
        )
    dests = doc.get("destinations")
    if not isinstance(dests, dict):
        return None, PreferenceProblem(
            "invalid_preference_shape",
            str(state_path),
            f"Expected 'destinations' mapping, got {type(dests).__name__}",
        )
    return dests, None


def read_pstack_skills_preference(
    dest_dir: Path | str,
    *,
    home_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    fs: Any = None,
) -> PreferenceReadResult:
    """Reads stored `--pstack-skills` mode for `dest_dir` without raising.

    Returns:
        `PreferenceReadResult`: `mode=None` with empty `problems` when no
        stored choice exists for `dest_dir`; a validated `mode` (`'auto'`,
        `'bundle'`, or `'omit'`) with empty `problems` on success; or
        `mode='auto'` with non-empty `problems` when reading, decoding,
        parsing, or resolving the target `sudo` home directory fails or is
        refused under sudo containment.
    """
    state_path = resolve_harness_install_state_path(home_dir=home_dir, state_file=state_file)
    raw, io_prob = _read_state_bytes(state_path, fs, home_dir=home_dir)
    if io_prob is not None:
        return PreferenceReadResult("auto", (io_prob,))
    if raw is None:
        return PreferenceReadResult(None, ())
    dests, parse_prob = _parse_state_doc(raw, state_path)
    if parse_prob is not None or dests is None:
        assert parse_prob is not None
        return PreferenceReadResult("auto", (parse_prob,))
    key = canonical_dest_dir_key(dest_dir)
    if key not in dests:
        return PreferenceReadResult(None, ())
    val = dests[key]
    if isinstance(val, str) and val in PSTACK_SKILLS_CHOICES:
        return PreferenceReadResult(val, ())
    return PreferenceReadResult("auto", (PreferenceProblem(
        "invalid_preference_mode", str(state_path),
        f"Invalid stored mode for {key}: got {val!r}, expected one of {PSTACK_SKILLS_CHOICES}",
    ),))


def _write_atomic_fallback(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_pstack_skills_preference(
    dest_dir: Path | str,
    mode: str,
    *,
    home_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    user_fs: Any = None,
) -> Path:
    """Persists `mode` keyed by canonical `dest_dir` via `UserHomeFs`.

    Existing unreadable, non-UTF-8, or schema-invalid state files are replaced
    with a fresh mapping containing only `dest_dir`.

    Returns:
        Absolute `Path` to the written `harness_install_state.json` file.

    Raises:
        ValueError: If `mode` is not in `PSTACK_SKILLS_CHOICES`.
        EmuCliError: Under `sudo`, if the target state path escapes
            `user_fs.home_dir` (`OUTSIDE_HOME_WRITE_REFUSED`), or if
            `resolve_target_user_identity()` / `UserHomeFs` containment fails
            (e.g. `INVALID_SUDO_UID`, `SYMLINK_TRAVERSAL_REFUSED`).
        OSError: Propagated from filesystem writes outside `UserHomeFs`.
    """
    if mode not in PSTACK_SKILLS_CHOICES:
        raise ValueError(
            f"Unsupported pstack_skills mode: got {mode!r}, expected one of {PSTACK_SKILLS_CHOICES}"
        )
    if user_fs is None:
        from install.user_home_fs import create_installer_user_home_fs, resolve_target_user_identity
        user_fs = create_installer_user_home_fs(resolve_target_user_identity())
    effective_home = home_dir if home_dir is not None else user_fs.home_dir
    state_path = resolve_harness_install_state_path(home_dir=effective_home, state_file=state_file)
    destinations: dict[str, str] = {}
    abs_state = os.path.abspath(state_path)
    in_user_home = user_fs.contains_path(abs_state)
    if not in_user_home and _is_sudo_escalated(user_fs):
        from core.errors import EmuCliError
        raise EmuCliError(
            f"Refused harness install state write outside verified home root: {str(state_path)!r}.",
            remediation=(
                f"Specify a state path inside '{user_fs.home_dir}' or run "
                "emu-dev-cli without sudo."
            ),
            error_code="OUTSIDE_HOME_WRITE_REFUSED",
        )
    raw, io_prob = _read_state_bytes(state_path, user_fs, home_dir=effective_home)
    if raw is not None and io_prob is None:
        dests, parse_prob = _parse_state_doc(raw, state_path)
        if parse_prob is None and dests is not None:
            destinations.update(
                (k, v) for k, v in dests.items()
                if isinstance(k, str) and isinstance(v, str) and v in PSTACK_SKILLS_CHOICES
            )
    destinations[canonical_dest_dir_key(dest_dir)] = mode
    payload = json.dumps(
        {"version": STATE_FORMAT_VERSION, "destinations": dict(sorted(destinations.items()))},
        indent=2,
        ensure_ascii=False,
    ) + "\n"
    if in_user_home:
        user_fs.atomic_write_text(abs_state, payload, mode=0o644)
    else:
        _write_atomic_fallback(state_path, payload)
    return state_path


def persist_pstack_skills_if_explicit(
    report: Mapping[str, Any] | None,
    requested_mode: str | None,
    *,
    user_fs: Any = None,
    home_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    fallback_dest_dir: Path | str | None = None,
) -> Path | None:
    """Persists an explicit flag choice only after a successful install."""
    if requested_mode is None or not isinstance(report, Mapping) or not report.get("installed"):
        return None
    dest = report.get("plugin_dir") or fallback_dest_dir
    if not dest:
        return None
    return write_pstack_skills_preference(
        dest, requested_mode, home_dir=home_dir, state_file=state_file, user_fs=user_fs
    )


def resolve_effective_pstack_mode(
    dest_dir: Path | str,
    requested_mode: str | None,
    *,
    home_dir: Path | str | None = None,
    fs: Any = None,
    default_mode: str | None = None,
    problem_factory: Any = None,
) -> tuple[str | None, list[Any]]:
    """Resolves explicit or stored `--pstack-skills` mode and problems."""
    if requested_mode is not None:
        return requested_mode, []
    pref = read_pstack_skills_preference(dest_dir, home_dir=home_dir, fs=fs)
    factory = problem_factory if problem_factory is not None else PreferenceProblem
    problems = [factory(p.code, p.path, p.detail) for p in pref.problems]
    mode = pref.mode if pref.mode is not None else default_mode
    return mode, problems


def merge_preference_problems(
    container: dict[str, Any],
    pref_problems: Sequence[Any],
    result_problems: Sequence[Any],
) -> list[Any]:
    """Prepends `pref_problems` to `container['problems']` when non-empty."""
    if pref_problems:
        container["problems"] = [p._asdict() for p in pref_problems] + list(
            container.get("problems", ())
        )
    return [*pref_problems, *result_problems]
