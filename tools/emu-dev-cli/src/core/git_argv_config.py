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
"""Pure zero-I/O Git config allowlist, env validation, and pure argv helpers.

Internal helper module; downstream callers should import via `core.git_argv`
(or `clients.git_service`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePath, PurePosixPath, PureWindowsPath
import re
from types import MappingProxyType
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

MAX_GIT_CONFIG_COUNT: Final[int] = 1024
_MAX_COUNT_DIGITS: Final[int] = len(str(MAX_GIT_CONFIG_COUNT))

PROHIBITED_GIT_PLUMBING_SUBCOMMANDS: Final[frozenset[str]] = frozenset({
    "daemon",
    "http-push",
    "receive-pack",
    "send-pack",
})

# Environment variables capable of executing arbitrary commands, redirecting
# repository/config discovery, or bypassing protocol checks. `GIT_PAGER` is
# permitted solely when equal to `""` or `"cat"` (mirroring `core.pager`).
UNSAFE_GIT_ENV_VARS: Final[frozenset[str]] = frozenset({
    "GIT_ALLOW_PROTOCOL",
    "GIT_ASKPASS",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_SYSTEM",
    "GIT_EDITOR",
    "GIT_EXEC_PATH",
    "GIT_EXTERNAL_DIFF",
    "GIT_PAGER",
    "GIT_PROXY_COMMAND",
    "GIT_SEQUENCE_EDITOR",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
    "GIT_TEMPLATE_DIR",
})

# Closed two-part case-insensitive allowlist for `git -c` and `GIT_CONFIG_*`.
# Deliberately excludes command/header injectors such as `http.extraheader`,
# `diff.external`, `core.fsmonitor`, `core.sshCommand`, `credential.helper`,
# `core.askPass`, `protocol.ext.allow`, `core.hooksPath`, `alias.*`, `remote.*`.
SAFE_GIT_CONFIG_KEYS: Final[frozenset[str]] = frozenset({
    "core.abbrev",
    "core.quotepath",
    "diff.mnemonicprefix",
    "diff.noprefix",
    "log.decorate",
    "log.follow",
    "protocol.version",
    "push.pushoption",
    "status.branch",
    "status.short",
    "user.email",
    "user.name",
})

_VALUE_REQUIRED_CONFIG_KEYS: Final[frozenset[str]] = frozenset({
    "protocol.version",
    "push.pushoption",
    "user.email",
    "user.name",
})

SAFE_GIT_CONFIG_PREFIXES: Final[frozenset[str]] = frozenset({
    "advice.",
    "color.",
})

SAFE_CORE_PAGER_VALUES: Final[frozenset[str]] = frozenset({"", "cat"})

SAFE_URL_INSTEADOF_RULES: Final[Mapping[str, str]] = MappingProxyType({
    "url.rpc://googleplex-android/.insteadof": "sso://googleplex-android/",
})

_SECTION_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9-]+\Z")
_VAR_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z][A-Za-z0-9-]*\Z")
_CANON_INDEX_RE: Final[re.Pattern[str]] = re.compile(r"\A(?:0|[1-9][0-9]*)\Z")
_WIN_DRIVE_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z]:")
_BAD_REF_CHARS: Final[frozenset[str]] = frozenset(
    {" ", "\t", "\n", "\r", "\x00", "~", "^", ":", "?", "*", "[", "\\"})


def has_control_chars(text: str) -> bool:
    """Returns True if `text` contains ASCII control characters or DEL."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def validate_git_branch_name(branch: str, *, full_ref: str = "") -> str:
    """Returns an error message if `branch` is a malformed Git ref/branch."""
    target = full_ref or branch
    if not branch:
        return f"Destination branch {target!r} must be non-empty."
    if (branch.startswith("/") or branch.endswith("/") or "//" in branch or
            ".." in branch or "@{" in branch or
            any(ch in _BAD_REF_CHARS for ch in branch) or
            has_control_chars(branch)):
        return (f"Malformed or wildcard branch name {target!r}; remove "
                "wildcards, control characters, '..', '@{', or whitespace.")
    for seg in branch.split("/"):
        if seg == "." or seg.endswith(".") or seg.endswith(".lock"):
            return (f"Malformed branch segment {seg!r} in {target!r}; "
                    "remove '.' or '.lock' components.")
    return ""


def extract_command_basename(argv0: str) -> str:
    """Returns the executable filename without path prefix or `.exe` suffix."""
    text = argv0.strip()
    if not text:
        return ""
    sep_idx = max(text.rfind("/"), text.rfind("\\"))
    base = text[sep_idx + 1:] if sep_idx >= 0 else text
    if base.lower().endswith(".exe"):
        base = base[:-4]
    return base


def collect_positional_only(args: Sequence[str]) -> list[str]:
    """Extracts positional tokens conservatively (stops option scan at `--`)."""
    out: list[str] = []
    after_dd = False
    for tok in args:
        if after_dd:
            out.append(tok)
        elif tok == "--":
            after_dd = True
        elif not tok.startswith("-") or tok == "-":
            out.append(tok)
    return out


def is_standalone_help_args(args: Sequence[str]) -> bool:
    """Returns True solely when `args` is a single `-h` or `--help` token."""
    return len(args) == 1 and args[0] in ("-h", "--help")


def consume_short_opt_value(
    chars: str,
    pos: int,
    args: Sequence[str],
    idx: int,
) -> tuple[str | None, int]:
    """Reads an attached `-o<val>` or next-token `-o <val>` operand."""
    rest = chars[pos + 1:]
    if rest:
        return (rest, 1)
    if idx + 1 < len(args):
        return (args[idx + 1], 2)
    return (None, 1)


def _is_windows_style_path(raw: str) -> bool:
    """Returns True for Windows drive or UNC paths."""
    return bool(_WIN_DRIVE_RE.match(raw) or raw.startswith("\\\\"))


def _collapse_dot_segments(
    parts: Sequence[str],
    *,
    anchored: bool,
) -> list[str]:
    """Lexically resolves `.` and `..` segments without touching the FS."""
    stack: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if stack and stack[-1] != "..":
                stack.pop()
            elif not anchored:
                stack.append("..")
            continue
        stack.append(part)
    return stack


def resolve_pure_path(
    base_cwd: str | PurePath,
    raw_path: str | PurePath = "",
) -> str:
    """Pure zero-I/O path join and lexical normalization for POSIX/Windows."""
    base_str = str(base_cwd) or "."
    raw_str = str(raw_path)

    if _is_windows_style_path(raw_str) or (_is_windows_style_path(base_str) and
                                           not raw_str.startswith("/")):
        joined = (PureWindowsPath(base_str) / PureWindowsPath(raw_str)
                  if raw_str else PureWindowsPath(base_str))
        anchor = joined.anchor
        rel_start = 1 if anchor else 0
        # Drive-relative paths (`C:foo`) have `anchor='C:'` and `root=''`.
        collapsed = _collapse_dot_segments(joined.parts[rel_start:],
                                           anchored=bool(joined.root))
        if not collapsed:
            return anchor if joined.root else f"{anchor}."
        if joined.root:
            return str(PureWindowsPath(anchor, *collapsed))
        return f"{anchor}{PureWindowsPath(*collapsed)}"

    if raw_str.startswith("/"):
        joined_posix = PurePosixPath(raw_str)
    elif base_str.startswith("/"):
        joined_posix = (PurePosixPath(base_str) / PurePosixPath(raw_str)
                        if raw_str else PurePosixPath(base_str))
    else:
        combined = f"{base_str}/{raw_str}" if raw_str else base_str
        joined_posix = PurePosixPath(combined)

    has_root = bool(joined_posix.root)
    rel_parts = joined_posix.parts[1:] if has_root else joined_posix.parts
    collapsed = _collapse_dot_segments(rel_parts, anchored=has_root)
    if has_root:
        return "/" + "/".join(collapsed)
    return "/".join(collapsed) if collapsed else "."


def normalize_git_config_key(raw_key: str) -> tuple[str, str, str] | None:
    """Splits a Git config key into `(section, subsection, var)` or `None`.

    Per `git-config(1)`, `section` and `var` are case-insensitive while the
    `subsection` stays case-sensitive (`url.<URL>.insteadOf`).
    """
    if not raw_key or has_control_chars(raw_key) or "." not in raw_key:
        return None
    first_dot = raw_key.find(".")
    last_dot = raw_key.rfind(".")
    section = raw_key[:first_dot]
    var = raw_key[last_dot + 1:]
    if not _SECTION_RE.match(section) or not _VAR_RE.match(var):
        return None
    subsection = "" if first_dot == last_dot else raw_key[first_dot +
                                                          1:last_dot]
    if first_dot != last_dot and not subsection:
        return None
    return (section.lower(), subsection, var.lower())


def is_safe_git_config_entry(
    key: str,
    value: str | None,
) -> tuple[bool, str]:
    """Validates one `-c` or `GIT_CONFIG_*` pair against the closed list."""
    if value is not None and has_control_chars(value):
        return (False,
                f"Git config value for {key!r} contains disallowed control "
                "characters; remove newline, carriage return, tab, or NUL.")
    parts = normalize_git_config_key(key)
    if parts is None:
        return (False, f"Malformed Git config key {key!r}; expected "
                "'section[.subsection].var' format.")
    section, subsection, var = parts
    if not subsection:
        canonical = f"{section}.{var}"
        if canonical == "core.pager":
            if value in SAFE_CORE_PAGER_VALUES:
                return (True, "")
            return (False,
                    f"Disallowed Git config 'core.pager={value!r}'; only '' or "
                    "'cat' is permitted to avoid arbitrary pager commands.")
        if canonical in SAFE_GIT_CONFIG_KEYS:
            if canonical in _VALUE_REQUIRED_CONFIG_KEYS and value is None:
                return (False, f"Git config {canonical!r} requires an explicit "
                        "'=<value>' assignment.")
            return (True, "")
        if f"{section}." in SAFE_GIT_CONFIG_PREFIXES:
            return (True, "")
        return (False,
                f"Disallowed Git config key {key!r}; only allowlisted keys, "
                "'color.*', 'advice.*', 'core.pager' ('' or 'cat'), or "
                "approved Google GoB 'url.*.insteadof' entries are permitted.")

    if section == "color" and all(subsection.split(".")):
        return (True, "")
    canonical_sub = f"{section}.{subsection}.{var}"
    expected = SAFE_URL_INSTEADOF_RULES.get(canonical_sub)
    if expected is not None:
        if value == expected:
            return (True, "")
        return (False,
                f"Disallowed value {value!r} for {canonical_sub!r}; expected "
                f"{expected!r}.")
    return (False, f"Disallowed Git config subsection key {key!r}; only "
            "'color.<slot>.<attr>' and approved 'url.*.insteadof' mappings are "
            "permitted.")


@dataclass(frozen=True)
class GitEnvConfigResult:
    """Validated result of inspecting `env_overrides` for Git config vars."""

    entries: tuple[tuple[str, str | None], ...] = ()
    unsafe_reasons: tuple[str, ...] = ()
    git_dir: str | None = None
    work_tree: str | None = None

    @property
    def has_unsafe(self) -> bool:
        """Returns True when any unsafe or malformed env override was found."""
        return bool(self.unsafe_reasons)


def _flush_raw_config_entries(
    key_vars: Mapping[str, str],
    val_vars: Mapping[str, str],
) -> tuple[tuple[str, str | None], ...]:
    """Collects sorted unparsed `GIT_CONFIG_KEY_*` pairs for audit capture."""
    return tuple((key_vars[suf], val_vars.get(suf)) for suf in sorted(key_vars))


def _parse_indexed_git_config_entries(
    raw_count: str,
    key_vars: Mapping[str, str],
    val_vars: Mapping[str, str],
    reasons: list[str],
) -> list[tuple[str, str | None]]:
    """Validates `GIT_CONFIG_COUNT` bounds and each indexed key/value pair."""
    if not _CANON_INDEX_RE.match(raw_count):
        reasons.append(
            f"Malformed GIT_CONFIG_COUNT={raw_count!r}; expected a canonical "
            "non-negative base-10 integer.")
        return list(_flush_raw_config_entries(key_vars, val_vars))
    if len(raw_count) > _MAX_COUNT_DIGITS or int(
            raw_count) > MAX_GIT_CONFIG_COUNT:
        reasons.append(
            f"GIT_CONFIG_COUNT={raw_count!r} exceeds the safety cap of "
            f"{MAX_GIT_CONFIG_COUNT}.")
        return list(_flush_raw_config_entries(key_vars, val_vars))

    count = int(raw_count)
    entries: list[tuple[str, str | None]] = []
    for suffix in sorted(set(key_vars) | set(val_vars)):
        bad_suffix = (not _CANON_INDEX_RE.match(suffix) or
                      len(suffix) > _MAX_COUNT_DIGITS or int(suffix) >= count)
        if bad_suffix:
            reasons.append(
                f"Out-of-range or malformed GIT_CONFIG index {suffix!r} for "
                f"GIT_CONFIG_COUNT={count}.")
            if suffix in key_vars:
                entries.append((key_vars[suffix], val_vars.get(suffix)))

    for idx in range(count):
        s_idx = str(idx)
        if s_idx not in key_vars or s_idx not in val_vars:
            reasons.append(
                f"Incomplete GIT_CONFIG entry at index {idx}: both "
                f"GIT_CONFIG_KEY_{idx} and GIT_CONFIG_VALUE_{idx} are required."
            )
            if s_idx in key_vars:
                entries.append((key_vars[s_idx], None))
            continue
        k_val, v_val = key_vars[s_idx], val_vars[s_idx]
        entries.append((k_val, v_val))
        ok, err = is_safe_git_config_entry(k_val, v_val)
        if not ok:
            reasons.append(err)
    return entries


def parse_git_config_env(
    env_overrides: Mapping[str, str] | None,) -> GitEnvConfigResult:
    """Extracts and validates `GIT_DIR`, `GIT_WORK_TREE`, `GIT_CONFIG_*`."""
    if not env_overrides:
        return GitEnvConfigResult()

    reasons: list[str] = []
    upper_map: dict[str, str] = {}
    for raw_name, raw_val in env_overrides.items():
        name, val = str(raw_name), str(raw_val)
        up = name.upper()
        if up in upper_map:
            reasons.append(
                f"Duplicate case-folded environment variable {name!r}; "
                "provide a single canonical uppercase key.")
        upper_map[up] = val

    for bad_var in sorted(UNSAFE_GIT_ENV_VARS):
        if bad_var not in upper_map:
            continue
        if bad_var == "GIT_PAGER" and upper_map[
                "GIT_PAGER"] in SAFE_CORE_PAGER_VALUES:
            continue
        reasons.append(
            f"Disallowed Git environment variable {bad_var!r}; remove it or "
            "use an allowlisted '-c key=value' option." if bad_var !=
            "GIT_PAGER" else
            f"Disallowed GIT_PAGER={upper_map['GIT_PAGER']!r}; only '' or "
            "'cat' is permitted.")

    git_dir = upper_map.get("GIT_DIR")
    if "GIT_DIR" in upper_map and not git_dir:
        reasons.append(
            "Empty GIT_DIR override is invalid; unset GIT_DIR or pass a "
            "valid repository path.")
        git_dir = None

    work_tree = upper_map.get("GIT_WORK_TREE")
    if "GIT_WORK_TREE" in upper_map and not work_tree:
        reasons.append(
            "Empty GIT_WORK_TREE override is invalid; unset it or pass a "
            "valid directory path.")
        work_tree = None

    key_vars = {
        k[len("GIT_CONFIG_KEY_"):]: v
        for k, v in upper_map.items()
        if k.startswith("GIT_CONFIG_KEY_")
    }
    val_vars = {
        k[len("GIT_CONFIG_VALUE_"):]: v
        for k, v in upper_map.items()
        if k.startswith("GIT_CONFIG_VALUE_")
    }

    if "GIT_CONFIG_COUNT" not in upper_map:
        entries: list[tuple[str, str | None]] = []
        if key_vars or val_vars:
            reasons.append(
                "Incomplete GIT_CONFIG_* tuple: GIT_CONFIG_KEY_*/VALUE_* set "
                "without GIT_CONFIG_COUNT.")
            entries = list(_flush_raw_config_entries(key_vars, val_vars))
    else:
        entries = _parse_indexed_git_config_entries(
            upper_map["GIT_CONFIG_COUNT"], key_vars, val_vars, reasons)

    return GitEnvConfigResult(entries=tuple(entries),
                              unsafe_reasons=tuple(reasons),
                              git_dir=git_dir,
                              work_tree=work_tree)
